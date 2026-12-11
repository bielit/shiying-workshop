import hashlib
import json
import os
import queue
import signal
import stat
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

from .config import DESKTOP, FROZEN, ROOT, data_dir
from .platform_runtime import LinuxSecrets, entry_args, group_identity, process_command, signal_group, system_route
from .platform_win.job_object import JobObject

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
MAX_MESSAGE = 8 * 1024 * 1024
AUTOMATION_STAGE_LIMITS = {
    "download": (20 * 60, 90),
    "convert": (30 * 60, 180),
}
PROGRESS_COUNTERS = {"download": ("receivedBytes", "completedSegments"), "convert": ("processedMs",)}


class StageDeadline:
    def __init__(self, limits, clock=time.monotonic):
        self.limits, self.clock = limits, clock
        self.stage = None
        self.started = self.advanced = None
        self.counters = {}

    def observe(self, kind, data):
        stage = data.get("stage")
        if kind not in ("progress", "checkpoint") or stage not in self.limits:
            return
        if self.stage == "convert" and stage == "download":
            return
        now = self.clock()
        if stage != self.stage:
            self.stage = stage
            self.started = self.advanced = now
            self.counters.clear()
        track = data.get("trackIndex", 0) if stage == "download" else 0
        if type(track) is not int or track not in (0, 1):
            return
        for counter in PROGRESS_COUNTERS[stage]:
            value = data.get(counter)
            key = track, counter
            if type(value) is int and value > self.counters.get(key, 0):
                self.counters[key] = value
                self.advanced = now

    def expired(self):
        if self.stage is None:
            return False
        total, idle = self.limits[self.stage]
        now = self.clock()
        return now - self.started >= total or now - self.advanced >= idle


def python_console():
    return str(Path(sys.executable).with_name("python.exe")) if os.name == "nt" else sys.executable


def worker_environment(root):
    env = os.environ.copy()
    env.update(PYTHONUTF8="1", PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTHONPATH", None)
    env["SHIYING_DATA_DIR"] = str(root)
    if os.name == "nt":
        env["SHIYING_CONVERT_MUTEX"] = "Local\\Shiying-encode-" + hashlib.sha256(
            str(DESKTOP).casefold().encode()).hexdigest()[:24]
    else:
        env["SHIYING_CONVERT_LOCK"] = str(root / "encode.lock")
    return env


class WorkerHost:
    def __init__(self, root=None):
        self.root = data_dir(root)

    def run(self, job, attempt, payload, on_event, command, force):
        local = payload["operation"] == "probe_local"
        args = entry_args("--worker", *(["--local-probe"] if local else []))
        if not FROZEN:
            args[0] = python_console()
        owner = JobObject() if os.name == "nt" else None
        events = queue.Queue(maxsize=256)
        proc = None
        reader_stop = threading.Event()
        deadline = StageDeadline(AUTOMATION_STAGE_LIMITS) if payload.get("automationLimits") else None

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

        reader = registration = life_read = life_write = None
        try:
            platform = {}
            if os.name != "nt":
                life_read, life_write = os.pipe()
                args += ["--life-fd", str(life_read)]
                platform.update(start_new_session=True, pass_fds=(life_read,))
            env = worker_environment(self.root)
            proc = subprocess.Popen(process_command(args, env), cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, env=env,
                                    creationflags=NO_WINDOW, **platform)
            if owner:
                owner.add(proc)
            else:
                os.close(life_read)
                life_read = None
                identity = group_identity(proc.pid)
                if identity is None:
                    raise MediaError("ENGINE")
                folder = self.root / "worker-groups"
                folder.mkdir(mode=0o700, exist_ok=True)
                registration = folder / f"{proc.pid}.json"
                LinuxSecrets._write(registration, json.dumps(identity).encode("utf-8"))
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
                if not stopped and deadline and deadline.expired():
                    from shared.engine.errors import describe
                    return "error", describe(MediaError("SERVICE_TIMEOUT"), deadline.stage)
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
                    if deadline and kind in ("progress", "checkpoint"):
                        deadline.observe(kind, data)
                    on_event(kind, data)
            if command() or force.is_set():
                return "done", {"state": "cancelled" if command() == "cancel" else "paused"}
            raise MediaError("ENGINE")
        finally:
            reader_stop.set()
            for fd in (life_read, life_write):
                if fd is not None:
                    os.close(fd)
            if proc:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            if owner:
                # This also stops tools beneath a failed or unresponsive worker.
                owner.close()
            if proc:
                if owner and proc.poll() is None:
                    proc.kill()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    if not owner:
                        signal_group(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=2)
                if reader:
                    reader.join(timeout=1)
                proc.stdout.close()
            if registration:
                registration.unlink(missing_ok=True)


def fetch_cover(payload, item, directory):
    if not item.get("covers"):
        return None
    proxy = payload.get("proxy", {"mode": "system"})
    cookies = parse_cookies(payload["cookieText"], payload["cookieSites"]) if payload.get("cookieText") else None
    net = Transport(**proxy, jar=cookies, resolver=system_route, remote=payload.get("remote", False),
                    allow_fake_ip=payload.get("allowFakeIp"), timeout=3)
    with net.bounded_metadata(size=2 * 1024**2, seconds=3):
        return cache_cover(net, item, directory)


IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff", ".tif", ".ico", ".svg", ".heic", ".avif"}
DOCUMENT_SUFFIXES = {".pdf", ".txt", ".zip", ".exe", ".doc", ".docx", ".rar", ".7z", ".csv", ".json"}


def inspect_local(source, ffprobe):
    try:
        status = source.stat()
    except FileNotFoundError:
        return {"reason": "文件找不到，可能已移动或删除。"}
    except OSError:
        return {"reason": "无法读取文件，请检查访问权限。"}
    if not stat.S_ISREG(status.st_mode):
        return {"reason": "请选择电脑上的普通文件。"}
    suffix = source.suffix.lower()
    details = {"sizeBytes": status.st_size, "ext": suffix}
    image_reason = "静态图片文件{}，当前仅支持音视频格式转换。".format(f"（后缀 {suffix}）" if suffix else "")
    try:
        info = probe(source, ffprobe, timeout=12)
    except (OSError, MediaError) as exc:
        code = getattr(exc, "code", None)
        if code == "ENGINE":
            return details | {"reason": "媒体探测未完成，请检查本机媒体工具或稍后重试。"}
        if code == "DRM":
            return details | {"reason": "文件包含受保护的媒体轨，无法转换。"}
        if code == "MISSING_FILE":
            return details | {"reason": "文件找不到，可能已移动或删除。"}
        if isinstance(exc, OSError):
            return details | {"reason": "无法读取文件，请检查访问权限。"}
        if suffix in IMAGE_SUFFIXES:
            return details | {"reason": image_reason}
        if suffix in DOCUMENT_SUFFIXES:
            return details | {"reason": f"非音视频文件（后缀 {suffix}），无法进行音视频格式转换。"}
        return details | {"reason": "文件已损坏或不包含可用音视频轨。"}
    container = info["container"]
    if container in ("image2", "image2pipe", "ico") or container.endswith("_pipe") or (
            suffix in IMAGE_SUFFIXES and info["durationMs"] <= 0 and not info["audio"]):
        return details | {"reason": image_reason}
    video = info["video"][0] if info["video"] else None
    audio = info["audio"][0] if info["audio"] else None
    if not (video or audio):
        return details | {"reason": "文件不包含可用音视频轨。"}
    return details | {"container": container, "durationMs": info["durationMs"], "video": video, "audio": audio}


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
        item = {"id": "local", "title": source.stem, "localProbe": inspect_local(source, payload["ffprobe"])}
        emit("metadata", {"items": [item]}, job, attempt)
        emit("done", {"state": "completed", "result": {"count": 1}}, job, attempt)
    except Exception as exc:
        emit("error", describe(exc, "probe"), job, attempt)


if __name__ == "__main__":
    local_probe()
