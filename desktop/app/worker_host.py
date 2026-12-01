import hashlib
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

from shared.engine.contracts import VERSION
from shared.engine.covers import cache_cover
from shared.engine.errors import MediaError
from shared.engine.ipc import RULES, validate
from shared.engine.policy import parse_cookies
from shared.engine.probe import probe
from shared.engine.transport import Transport

from .config import DATA, DESKTOP, FFMPEG, FFPROBE, FROZEN, ROOT
from .platform_win.job_object import JobObject
from .platform_win.proxy import system_route
from .repository import uid

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
MAX_MESSAGE = 8 * 1024 * 1024


def python_console():
    return str(Path(sys.executable).with_name("python.exe")) if os.name == "nt" else sys.executable


def worker_environment():
    env = os.environ.copy()
    env.update(PYTHONUTF8="1", PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1")
    if FROZEN:
        env.pop("PYTHONPATH", None)
    else:
        env["PYTHONPATH"] = os.pathsep.join(map(str, (DESKTOP / "app" / "worker_hooks", ROOT)))
    env["SHIYING_CONVERT_MUTEX"] = "Local\\Shiying-encode-" + hashlib.sha256(
        str(DESKTOP).casefold().encode()).hexdigest()[:24]
    return env


class WorkerHost:
    def run(self, job, attempt, payload, on_event, command, force):
        local = payload["operation"] == "probe_local"
        if FROZEN:
            args = [sys.executable, "--worker"]
            if local:
                args.append("--local-probe")
        else:
            module = "desktop.app.worker_host" if local else "shared.engine.worker"
            args = [python_console(), "-m", module]
        owner = JobObject() if os.name == "nt" else None
        events = queue.Queue(maxsize=256)
        proc = None
        reader_stop = threading.Event()

        def put(event):
            while not reader_stop.is_set():
                try:
                    events.put(event, timeout=.1)
                    return
                except queue.Full:
                    pass

        def read():
            try:
                while line := proc.stdout.readline(MAX_MESSAGE + 1):
                    if len(line) > MAX_MESSAGE:
                        break
                    put(json.loads(line))
            except (ValueError, OSError):
                pass
            finally:
                put(None)

        def send(kind, body, **extra):
            event = {"type": kind, "jobId": job, "attempt": attempt, "payload": body, **extra}
            if not local:
                validate(event, RULES[kind])
            proc.stdin.write((json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8"))
            proc.stdin.flush()

        reader = None
        try:
            proc = subprocess.Popen(args, cwd=ROOT,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, env=worker_environment(),
                                    creationflags=NO_WINDOW)
            if owner:
                owner.add(proc)
            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            ready_at = time.monotonic() + 12
            started = False
            stopped = None
            stop_at = None
            while not force.is_set():
                requested = command()
                if requested and requested != stopped:
                    if started and not local:
                        send(requested, {})
                    stopped, stop_at = requested, time.monotonic() + (0 if local else 8)
                if stop_at is not None and time.monotonic() >= stop_at:
                    break
                try:
                    msg = events.get(timeout=.1)
                except queue.Empty:
                    if not started and time.monotonic() >= ready_at:
                        raise MediaError("ENGINE")
                    continue
                if not isinstance(msg, dict):
                    break
                kind, data = msg["type"], msg["payload"]
                if kind == "ready" and not started:
                    if data.get("version") != VERSION:
                        raise MediaError("VERSION")
                    if stopped:
                        break
                    send("start", payload)
                    started = True
                    continue
                if not started or (msg["jobId"], msg["attempt"]) != (job, attempt):
                    continue
                if kind == "routeRequest":
                    if not stopped:
                        send("routeResult", {"route": system_route(data["url"])}, requestId=msg["requestId"])
                elif kind in ("error", "done"):
                    return kind, data
                elif not stopped and kind in ("progress", "checkpoint", "metadata"):
                    on_event(kind, data)
            if command() or force.is_set():
                return "done", {"state": "cancelled" if command() == "cancel" else "paused"}
            raise MediaError("ENGINE")
        finally:
            reader_stop.set()
            if proc:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            if owner:
                # This also stops tools beneath a failed or unresponsive worker.
                owner.close()
            if proc:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
                if reader:
                    reader.join(timeout=1)
                proc.stdout.close()


def fetch_cover(payload, item, directory):
    if not item.get("covers"):
        return None
    proxy = payload.get("proxy", {"mode": "system"})
    cookies = parse_cookies(payload["cookieText"], payload["cookieSites"]) if payload.get("cookieText") else None
    net = Transport(**proxy, jar=cookies, resolver=system_route, remote=payload.get("remote", False), timeout=3)
    return cache_cover(net, item, directory)

def local_probe():
    def emit(kind, payload, job="00000000-0000-0000-0000-000000000000", attempt=1):
        sys.stdout.buffer.write((json.dumps({"type": kind, "jobId": job, "attempt": attempt,
                                            "payload": payload}, ensure_ascii=False) + "\n").encode())
        sys.stdout.buffer.flush()

    from shared.engine.errors import describe
    emit("ready", {"version": VERSION})
    message = json.loads(sys.stdin.buffer.readline(MAX_MESSAGE + 1))
    job, attempt, payload = message["jobId"], message["attempt"], message["payload"]
    try:
        source = Path(payload["input"])
        info = probe(source, str(FFPROBE))
        if not (info["video"] or info["audio"]):
            raise MediaError("NO_MEDIA")
        video = info["video"][0] if info["video"] else None
        cover = None
        if video:
            path = DATA / "covers" / (uid() + ".jpg")
            result = subprocess.run([str(FFMPEG), "-nostdin", "-loglevel", "error", "-n", "-protocol_whitelist",
                                     "file,pipe", "-i", str(source), "-map", "0:" + str(video["index"]),
                                     "-frames:v", "1", "-vf", "scale=320:-2", str(path)],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=8, creationflags=NO_WINDOW)
            if result.returncode == 0:
                cover = str(path)
        item = {"id": "local", "title": source.stem, "durationMs": info["durationMs"], "selected": True,
                "label": "无声视频" if video and info["silent"] else "", "qualities": [], "localCover": cover,
                "audioTracks": [{"id": t["index"], "channels": t["channels"]} for t in info["audio"]],
                "defaultAudio": info["audio"][0]["index"] if info["audio"] else None}
        emit("metadata", {"items": [item]}, job, attempt)
        emit("done", {"state": "completed", "result": {"count": 1}}, job, attempt)
    except Exception as exc:
        emit("error", describe(exc, "probe"), job, attempt)


if __name__ == "__main__":
    local_probe()
