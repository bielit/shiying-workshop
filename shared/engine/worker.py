"""Run one job at a time; stdin remains responsive while tools or routes are pending."""
import json
import os
import re
import sys
import threading
import time
from decimal import Decimal
from pathlib import Path
from urllib.parse import urljoin, urlsplit

if __package__ in ("",None):
    sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
    __package__ = "shared.engine"

from .contracts import VERSION
from .covers import cache_cover
from .download import (CONTENT_RANGE, Control, Downloader, direct_track, file_signature, media_file,
                       probe_file, request_headers, sample)
from .errors import MediaError, describe, diagnostic_host
from .extract import duration_ms, extract
from .ipc import Channel, RULES, validate
from .policy import check_hls, check_mp4, parse_cookies
from .presets import build, execute, execute_target, native_media_extension
from .probe import probe
from .runtime_paths import FROZEN, bundled
from .transport import Transport

BOOT = "00000000-0000-0000-0000-000000000000"
FFMPEG = str(bundled("bin/ffmpeg.exe")) if FROZEN else "ffmpeg"
FFPROBE = str(bundled("bin/ffprobe.exe")) if FROZEN else "ffprobe"


def duration_reason(value, limits):
    if not value:
        return "DURATION_UNKNOWN"
    return "DURATION_EXCEEDED" if value > limits["maxDurationMs"] else None


def hls_duration(url, net, headers, depth=0):
    if depth >= 4:
        return None
    raw, base = net.small(url, limit=512 * 1024, headers=headers)
    text = raw.decode("utf-8-sig")
    check_hls(text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    variants = [(int(rate[1]) if rate else 0, urljoin(base, lines[i + 1]))
                for i, line in enumerate(lines[:-1]) if line.startswith("#EXT-X-STREAM-INF:")
                for rate in [re.search(r"(?:[:,])BANDWIDTH=(\d+)", line)]]
    if variants:
        return hls_duration(max(variants)[1], net, headers, depth + 1)
    if "#EXT-X-ENDLIST" not in lines:
        raise MediaError("LIVE")
    lengths = re.findall(r"(?m)^#EXTINF:(\d+(?:\.\d+)?),", text)
    count = sum(not line.startswith("#") for line in lines)
    return duration_ms(sum(map(Decimal, lengths)), precise=True) if lengths and len(lengths) == count else None


def mp4_duration(url, net, headers):
    """Read only top-level headers and the movie header, skipping over media data."""
    def read(offset, size):
        with net.open(url, headers={**headers, "Range": f"bytes={offset}-{offset + size - 1}"}, timeout=4) as res:
            match = CONTENT_RANGE.fullmatch(res.headers.get("Content-Range", ""))
            if res.status == 206 and match and int(match[1]) == offset:
                return res.read(min(size, int(match[2]) - offset + 1)), int(match[3])
            if res.status == 200 and offset == 0:
                return res.read(size), 0
            return b"", 0

    def boxes(offset, end):
        for _ in range(16):
            raw, size = read(offset, 16)
            end = min(end, size) if size else end
            if len(raw) < 8:
                return
            length, tag = int.from_bytes(raw[:4], "big"), raw[4:8]
            header = 16 if length == 1 else 8
            if length == 1:
                length = int.from_bytes(raw[8:16], "big")
            if length < header or offset + length > end:
                return
            yield tag, offset + header, offset + length
            offset += length
            if offset >= end:
                return

    for tag, start, end in boxes(0, 2**63):
        if tag == b"moov":
            for field, position, stop in boxes(start, end):
                if field != b"mvhd":
                    continue
                raw, _ = read(position, min(32, stop - position))
                if len(raw) < 20 or raw[0] not in (0, 1):
                    return None
                index, width = (20, 8) if raw[0] else (12, 4)
                rate = int.from_bytes(raw[index:index + 4], "big")
                ticks = int.from_bytes(raw[index + 4:index + 4 + width], "big")
                return (ticks * 1000 + rate - 1) // rate if rate and ticks and ticks != 256**width - 1 else None
    return None


def bounded_duration(fmt, net, work, ffprobe, control):
    url, headers = fmt["url"], request_headers(fmt.get("http_headers"))
    if "m3u8" in fmt.get("protocol", "") or urlsplit(url).path.lower().endswith(".m3u8"):
        return hls_duration(url, net, headers)
    fragments = fmt.get("fragments") or ()
    if fragments:
        durations = [duration_ms(piece.get("duration"), precise=True) for piece in fragments[:4097]]
        return sum(durations) if len(durations) <= 4096 and all(durations) else None
    control.check()
    limit = 512 * 1024
    head, final = sample(url, net, headers, limit)
    if head[4:8] in (b"ftyp", b"moov", b"mdat"):
        check_mp4(head)
        duration = mp4_duration(final, net, headers)
        if duration:
            return duration
    if len(head) >= limit or not head or not ffprobe:
        return None
    # A short sample may be a whole small file. Confirm the representation's length.
    file = probe_file(url, net, headers)
    if file["sizeBytes"] != len(head):
        return None
    work.mkdir(parents=True, exist_ok=True)
    from uuid import uuid4
    path = work / (uuid4().hex + ".sample")
    try:
        with path.open("xb") as out:
            out.write(head)
        return probe(path, ffprobe, timeout=4, automation=True)["durationMs"]
    finally:
        path.unlink(missing_ok=True)


def gate_metadata(items, tracks, net, root, ffprobe, control, limits):
    for item in items:
        control.check()
        if item.get("reasonCode") != "LIVE" and not item.get("durationMs"):
            ids = {item.get("defaultVideo"), item.get("defaultAudio")} - {None}
            try:
                durations = [bounded_duration(tracks[item["id"]][fid], net, root, ffprobe, control)
                             for fid in ids]
                if durations and all(durations):
                    item["durationMs"] = max(durations)
            except Exception as exc:
                control.check()
                if isinstance(exc, MediaError) and exc.code in ("LIVE", "DRM", "DESTINATION"):
                    item["reasonCode"] = exc.code
        item["reasonCode"] = item.get("reasonCode") or duration_reason(item.get("durationMs"), limits)


def inspect_file(url, net):
    info = probe_file(url, net)
    if media_file(info):
        return info, True
    head, _ = sample(url, net, limit=4096)
    return info, media_file(info, head)


def admit_plain_file(info, data):
    if media_file(info, data):
        raise MediaError("SOURCE_CHANGED")


def perform(p, job, attempt, chan, control):
    def emit(t,data):
        chan.emit(t,job,attempt,data)

    def complete(result):
        control.check()
        if "sha256" in result and not limits:
            result = result | {"fileSignature": file_signature(Path(result["path"]).stat())}
        emit("done", {"state": "completed", "result": result})
    stage = "ipc"
    net = None
    try:
        op = p["operation"]
        config = p.get("proxy",{"mode":"system"})
        jar = parse_cookies(p["cookieText"],p.get("cookieSites",[])) if p.get("cookieText") else None
        net = Transport(**config,jar=jar,remote=p.get("remote",False),
                        allow_loopback=os.environ.get("SHIYING_ALLOW_LOOPBACK") == "1",
                        allow_fake_ip=p.get("allowFakeIp"),
                        resolver=lambda url:chan.resolve(job,attempt,url,control))
        ffprobe = p.get("ffprobe",FFPROBE)
        ffmpeg = p.get("ffmpeg", FFMPEG)
        tools_ready = bool(ffprobe and ffmpeg)
        limits = p.get("automationLimits")
        preset = p.get("presetId", "mp4_hd")
        if not tools_ready and (op == "convert_local" or op == "download_and_convert" and (
                preset != "source_copy" or p.get("advanced") or limits)):
            raise MediaError("MEDIA_TOOLS_MISSING")
        root = Path(p.get("workDir", ".")).resolve() / job
        backend_budget = {"work_budget": limits["workBudgetBytes"] - limits["targetBytes"] - 2 * 1024**2} if limits else {}
        if op=="test_connection":
            stage = "connection"
            result = net.test_connection(p.get("url","https://x.com/"))
        elif op == "probe_file":
            stage = "probe"
            if limits:
                with net.bounded_metadata():
                    result, is_media = inspect_file(p["url"], net)
                    if is_media:
                        items, tracks = extract(p["url"], net, automation=True)
                        gate_metadata(items, tracks, net, root, ffprobe, control, limits)
                        emit("metadata", {"items": items})
                        result = {"count": len(items)}
            else:
                result = probe_file(p["url"], net)
        elif op == "download_file":
            options = {}
            if limits:
                stage = "probe"
                with net.bounded_metadata():
                    info = probe_file(p["url"], net)
                    if info["sizeBytes"] is not None and info["sizeBytes"] > limits["targetBytes"]:
                        raise MediaError("FILE_TOO_LARGE")
                    head, _ = sample(p["url"], net, limit=4096)
                    admit_plain_file(info, head)
                options = {"probed": info}
                backend_budget.update(file_limit=limits["targetBytes"], admit_file=admit_plain_file)
            stage = "download"
            dl = Downloader(net, root, control, lambda d:emit("progress",d), lambda d:emit("checkpoint",d),
                            **backend_budget)
            emit("progress", {"stage": stage})
            result = dl.multi_direct(p["url"], "file", p.get("threads", 8), p.get("retries", 5),
                                     expected_filename=p.get("filename"), **options)
        elif op=="probe_url":
            stage = "extract"
            if limits:
                with net.bounded_metadata():
                    items, tracks = extract(p["url"], net, automation=True)
                    gate_metadata(items, tracks, net, root, ffprobe, control, limits)
            else:
                items,_ = extract(p["url"],net)
            if p.get("coverDir"):
                cover_net = Transport(**config, jar=jar, resolver=net.resolver, timeout=3,
                                      remote=p.get("remote", False), allow_fake_ip=p.get("allowFakeIp"))
                deadline = time.monotonic() + 8
                for item in items:
                    control.check()
                    if time.monotonic() < deadline:
                        item["localCover"] = cache_cover(cover_net, item, p["coverDir"])
                    item.pop("covers", None)
            emit("metadata",{"items":items})
            result = {"count":len(items)}
        else:
            audio = None
            source_ext = None
            if op=="download_and_convert":
                track_index = 0
                def download_event(kind, data):
                    emit(kind, data | {"trackIndex": track_index} if limits else data)

                dl = Downloader(net,root,control,
                                lambda d:download_event("progress", d),
                                lambda d:download_event("checkpoint", d),
                                **backend_budget)
                for refresh in range(2):
                    stage = "extract"
                    emit("progress", {"stage": stage})
                    mid = p.get("mediaId")
                    if limits:
                        with net.bounded_metadata():
                            items, tracks = extract(p["url"], net, automation=True)
                            gate_metadata([i for i in items if i["id"] == mid], tracks, net, root,
                                          ffprobe, control, limits)
                    else:
                        items, tracks = extract(p["url"], net)
                    item = next((i for i in items if i["id"]==mid),None)
                    if not item:
                        raise MediaError("FORMAT_CHANGED")
                    if limits and item.get("reasonCode"):
                        emit("metadata", {"items": [item]})
                        raise MediaError(item["reasonCode"])
                    vid = p.get("videoId",item["defaultVideo"])
                    aid = p.get("audioId",item["defaultAudio"])
                    ids = list(dict.fromkeys(i for i in (vid,aid) if i is not None))
                    if not ids or any(i not in tracks[mid] for i in ids):
                        raise MediaError("FORMAT_CHANGED")
                    native = not tools_ready
                    if native and (len(ids) != 1 or not direct_track(tracks[mid][ids[0]])):
                        raise MediaError("MEDIA_TOOLS_MISSING")
                    stage = "download"
                    emit("progress", {"stage": stage})
                    try:
                        files = []
                        for track_index, track_id in enumerate(ids):
                            files.append(dl.track(tracks[mid][track_id], mid+"/"+track_id,
                                                  p.get("threads", 8), p.get("retries", 5)))
                        break
                    except Exception as exc:
                        if refresh or describe(exc,stage)["code"]!="FORBIDDEN":
                            raise
                source = files[0]["path"]
                track = tracks[mid][ids[0]]
                if native:
                    extension = native_media_extension(source, track)
                    complete(files[0] | {"originalExtension": extension})
                    return
                audio = files[1]["path"] if len(files)>1 else None
                source_ext = track.get("ext")
            else:
                source,audio = p["input"],p.get("audioInput")
            control.check()
            stage = "probe"
            if op == "download_and_convert":
                emit("progress", {"stage": stage})
            info = probe(source,ffprobe,automation=True) if limits else probe(source,ffprobe)
            audio_info = (probe(audio,ffprobe,automation=True) if limits else probe(audio,ffprobe)) if audio else None
            if limits:
                measured = max(info["durationMs"] or 0, (audio_info or {}).get("durationMs") or 0)
                if reason := duration_reason(measured, limits):
                    item["durationMs"], item["reasonCode"] = measured or None, reason
                    emit("metadata", {"items": [item]})
                    raise MediaError(reason)
            stage = "convert"
            args = {"audio_path":audio,"audio_info":audio_info,"audio_index":p.get("audioIndex"),
                    "binary":ffmpeg}
            if limits:
                result = execute_target(p.get("presetId","mp4_chat"), source, info, root, limits,
                                        ffprobe, control, emit, **args)
            else:
                plan = build(p.get("presetId","mp4_hd"),source,info,root,p.get("advanced"), source_ext=source_ext, **args)
                emit("checkpoint",{"stage":stage,"strategy":plan["strategy"],"reason":plan["reason"]})
                result = execute(plan,ffprobe,control,lambda d:emit("progress",d))
        complete(result)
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

