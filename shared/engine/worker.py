"""Run one job at a time; stdin remains responsive while tools or routes are pending."""
import json
import sys
import threading
import time
from pathlib import Path

if __package__ in ("",None):
    sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
    __package__ = "shared.engine"

from .contracts import VERSION
from .covers import cache_cover
from .download import Control, Downloader, probe_file
from .errors import MediaError, describe, diagnostic_host
from .extract import extract
from .ipc import Channel, RULES, validate
from .policy import parse_cookies
from .presets import build, execute
from .probe import probe
from .runtime_paths import FROZEN, bundled
from .transport import Transport

BOOT = "00000000-0000-0000-0000-000000000000"
FFMPEG = str(bundled("bin/ffmpeg.exe")) if FROZEN else "ffmpeg"
FFPROBE = str(bundled("bin/ffprobe.exe")) if FROZEN else "ffprobe"


def perform(p, job, attempt, chan, control):
    def emit(t,data):
        chan.emit(t,job,attempt,data)
    stage = "ipc"
    net = None
    try:
        op = p["operation"]
        config = p.get("proxy",{"mode":"system"})
        jar = parse_cookies(p["cookieText"],p.get("cookieSites",[])) if p.get("cookieText") else None
        net = Transport(**config,jar=jar,remote=p.get("remote",False),
                        resolver=lambda url:chan.resolve(job,attempt,url,control))
        ffprobe = p.get("ffprobe",FFPROBE)
        if op=="test_connection":
            stage = "connection"
            result = net.test_connection(p.get("url","https://x.com/"))
        elif op == "probe_file":
            stage = "probe"
            result = probe_file(p["url"], net)
        elif op == "download_file":
            stage = "download"
            root = Path(p["workDir"]).resolve() / job
            dl = Downloader(net, root, control, lambda d:emit("progress",d), lambda d:emit("checkpoint",d))
            emit("progress", {"stage": stage})
            result = dl.multi_direct(p["url"], "file", p.get("threads", 8), p.get("retries", 5),
                                     expected_filename=p.get("filename"))
        elif op=="probe_url":
            stage = "extract"
            items,_ = extract(p["url"],net)
            if p.get("coverDir"):
                cover_net = Transport(**config, jar=jar, resolver=net.resolver, timeout=3,
                                      remote=p.get("remote", False))
                deadline = time.monotonic() + 8
                for item in items:
                    control.check()
                    if time.monotonic() < deadline:
                        item["localCover"] = cache_cover(cover_net, item, p["coverDir"])
                    item.pop("covers", None)
            emit("metadata",{"items":items})
            result = {"count":len(items)}
        else:
            root = Path(p["workDir"]).resolve()/job
            audio = None
            if op=="download_and_convert":
                dl = Downloader(net,root,control,lambda d:emit("progress",d),lambda d:emit("checkpoint",d))
                for refresh in range(2):
                    stage = "extract"
                    emit("progress", {"stage": stage})
                    items,tracks = extract(p["url"],net)
                    mid = p.get("mediaId")
                    item = next((i for i in items if i["id"]==mid),None)
                    if not item:
                        raise MediaError("FORMAT_CHANGED")
                    vid = p.get("videoId",item["defaultVideo"])
                    aid = p.get("audioId",item["defaultAudio"])
                    ids = list(dict.fromkeys(i for i in (vid,aid) if i is not None))
                    if not ids or any(i not in tracks[mid] for i in ids):
                        raise MediaError("FORMAT_CHANGED")
                    stage = "download"
                    emit("progress", {"stage": stage})
                    try:
                        files = [dl.track(tracks[mid][i], mid+"/"+i, p.get("threads", 8), p.get("retries", 5))["path"] for i in ids]
                        break
                    except Exception as exc:
                        if refresh or describe(exc,stage)["code"]!="FORBIDDEN":
                            raise
                source = files[0]
                audio = files[1] if len(files)>1 else None
            else:
                source,audio = p["input"],p.get("audioInput")
            control.check()
            stage = "probe"
            if op == "download_and_convert":
                emit("progress", {"stage": stage})
            info = probe(source,ffprobe)
            audio_info = probe(audio,ffprobe) if audio else None
            stage = "convert"
            plan = build(p.get("presetId","mp4_hd"),source,info,root,p.get("advanced"),
                         audio_path=audio,audio_info=audio_info,audio_index=p.get("audioIndex"),
                         binary=p.get("ffmpeg",FFMPEG))
            emit("checkpoint",{"stage":stage,"strategy":plan["strategy"],"reason":plan["reason"]})
            result = execute(plan,ffprobe,control,lambda d:emit("progress",d))
        control.check()
        emit("done",{"state":"completed","result":result})
    except Exception as exc:
        if control.event.is_set():
            emit("done",{"state":"cancelled" if control.reason=="CANCELLED" else "paused"})
        else:
            url = p.get("url", "")
            debug = {"host": diagnostic_host(url)}
            if net is not None:
                debug = net.diagnostic(url)
                debug["secrets"] = net.redact_values()
            emit("error",describe(exc,stage,debug))


def main():
    chan = Channel()
    chan.emit("ready",BOOT,1,{"version":VERSION})
    active, thread = None,None
    while line := sys.stdin.buffer.readline(8*1024**2+1):
        job,attempt = BOOT,1
        try:
            if len(line)>8*1024**2:
                raise MediaError("PARAMETER")
            event = json.loads(line)
            kind = event["type"]
            if kind not in ("start","routeResult","pause","cancel"):
                raise MediaError("PARAMETER")
            if isinstance(event.get("jobId"), str) and type(event.get("attempt")) is int:
                job, attempt = event["jobId"], event["attempt"]
            validate(event,RULES[kind])
            if kind=="routeResult":
                chan.route_result(event)
            elif kind=="start":
                if thread and thread.is_alive():
                    raise MediaError("BUSY")
                control = Control()
                active = (job,attempt)
                thread = threading.Thread(target=perform,args=(event["payload"],job,attempt,chan,control))
                thread.start()
            elif active==(job,attempt):
                control.stop(kind=="cancel")
        except Exception as exc:
            chan.emit("error",job,attempt,describe(exc,"ipc",{}))
    if thread:
        thread.join()


if __name__=="__main__":
    main()

