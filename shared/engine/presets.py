import math
import queue
import subprocess
import threading
import uuid
from pathlib import Path

from .contracts import PRESETS, SPEC
from .download import Control, digest
from .errors import MediaError, describe, redact_diagnostic
from .probe import MEDIA_DEMUXERS, NO_WINDOW, probe
from .progress import Progress


def options(preset, advanced, length):
    if preset not in PRESETS or not isinstance(advanced,dict):
        raise MediaError("PARAMETER")
    spec = PRESETS[preset]
    for k,v in advanced.items():
        if k not in spec["advanced"] or type(v) is not int:
            raise MediaError("PARAMETER")
        limits = {**SPEC["advanced"][k],**spec["limits"].get(k,{})}
        if v<limits["minimum"] or v>limits.get("maximum",v):
            raise MediaError("PARAMETER")
    if {"durationMs","endMs"} <= advanced.keys():
        raise MediaError("PARAMETER")
    args = {**spec["defaults"],**advanced}
    start = args.get("startMs",0)
    end = advanced.get("endMs",start+args["durationMs"] if "durationMs" in args else length)
    if length and end:
        end = min(end,length)
    duration = end-start if end else None
    if duration is not None and duration<=0 or (preset=="gif_clip" and not 100<=duration<=30000):
        raise MediaError("PARAMETER")
    return args,start,duration


def aac_ok(a):
    return (a["codec"]=="aac" and a["profile"].lower() in ("lc","aac lc","aac-lc")
            and a["channels"] in (1,2) and a["rate"] in (44100,48000))


def codec_family(value):
    value = (value or "").lower()
    if value in ("mp4a.69", "mp4a.6b"):
        return "mp3"
    codec = value.split(".", 1)[0]
    return {"avc1": "h264", "avc3": "h264", "hev1": "hevc", "hvc1": "hevc",
            "vp09": "vp9", "vp08": "vp8", "av01": "av1", "mp4a": "aac"}.get(codec, codec)


SOURCE_CONTAINERS = {
    "mp4": ("mov", "mp4"), "m4v": ("mov", "mp4"), "mov": ("mov", "mov"),
    "mkv": ("matroska", "matroska"), "webm": ("webm", "webm"),
    "m4a": ("mov", "ipod"), "mka": ("matroska", "matroska"),
    "avi": ("avi", "avi"), "ts": ("mpegts", "mpegts"), "gif": ("gif", "gif"),
    "mp3": ("mp3", "mp3"), "aac": ("aac", "adts"), "wav": ("wav", "wav"),
    "flac": ("flac", "flac"), "ogg": ("ogg", "ogg"), "opus": ("ogg", "opus"),
    "aiff": ("aiff", "aiff"), "aif": ("aiff", "aiff"),
}


def source_copy_needs_tools(preset, advanced, video, audio, tracks):
    ids = {video, audio} - {None}
    return (preset != "source_copy" or bool(advanced) or len(ids) != 1
            or any(track.get("directFile") is False or track["id"] == "hls"
                   for track in tracks if track["id"] in ids))


def native_media_extension(path, fmt):
    """Check container signatures before publishing the verified download verbatim."""
    with Path(path).open("rb") as source:
        head = source.read(4096)
    suffix = (fmt.get("ext") or "").lower()
    mime = fmt.get("mime") or ""
    if head[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free"):
        return suffix if suffix in ("mp4", "m4v", "mov", "m4a", "3gp", "3g2") else (
            "m4a" if mime == "audio/mp4" or fmt.get("vcodec") == "none" else
            "mov" if mime == "video/quicktime" else "mp4")
    if head.startswith(b"\x1aE\xdf\xa3"):
        return suffix if suffix in ("webm", "mkv", "mka") else (
            "webm" if b"webm" in head[:256] or mime.endswith("/webm") else
            "mka" if fmt.get("vcodec") == "none" else "mkv")
    if head.startswith(b"OggS"):
        return suffix if suffix in ("ogg", "ogv", "oga", "opus") else (
            "ogv" if mime == "video/ogg" else "ogg")
    if head.startswith(b"RIFF"):
        if head[8:12] == b"WAVE":
            return "wav"
        if head[8:12] == b"AVI ":
            return "avi"
    if head.startswith(b"FORM") and head[8:12] in (b"AIFF", b"AIFC"):
        return suffix if suffix in ("aif", "aiff") else "aiff"
    if len(head) >= 377 and head[0] == head[188] == head[376] == 0x47:
        return "ts"
    for prefix, ext in ((b"GIF87a", "gif"), (b"GIF89a", "gif"), (b"fLaC", "flac"),
                        (b"FLV\x01", "flv"), (b"ID3", "mp3"),
                        (b"\0\0\1\xba", "mpeg"), (b"\0\0\1\xb3", "mpeg")):
        if head.startswith(prefix):
            return suffix if ext == "mpeg" and suffix in ("mpg", "mpeg") else ext
    if len(head) >= 7 and head[0] == 0xff and head[1] & 0xe0 == 0xe0:
        return "aac" if head[1] & 0xf6 == 0xf0 else "mp3"
    raise MediaError("DAMAGED")


def original_extension(container, suffix, *, video, audio_codec):
    demuxers = container.split(",")
    if suffix in SOURCE_CONTAINERS and SOURCE_CONTAINERS[suffix][0] in demuxers:
        return suffix
    if "mov" in demuxers:
        return "mp4" if video else "m4a"
    if "matroska" in demuxers:
        return "mkv" if video else "mka"
    if "ogg" in demuxers:
        return "opus" if not video and audio_codec == "opus" else "ogg"
    return next((ext for ext, (demuxer, _) in SOURCE_CONTAINERS.items() if demuxer in demuxers), "")


def source_copy_format(extension, video_codec, audio_codec, *, separate=False):
    """Select the output muxer from the container and codecs of the selected tracks."""
    video, audio = codec_family(video_codec), codec_family(audio_codec)
    if extension == "webm" and (video in ("vp8", "vp9", "av1") or not video) and audio in ("", "vorbis", "opus"):
        return "webm", "webm"
    if video:
        if extension == "mkv":
            return "mkv", "matroska"
        if extension in ("mp4", "m4v", "mov") and (not separate or (
                video in ("h264", "hevc", "av1", "mpeg4") and audio in ("", "aac", "mp3", "alac"))):
            return extension, SOURCE_CONTAINERS[extension][1]
        if not separate and extension in ("avi", "ts", "gif", "ogg"):
            return extension, SOURCE_CONTAINERS[extension][1]
        if not extension and video == "h264" and audio in ("", "aac"):
            return "mp4", "mp4"
        return "mkv", "matroska"
    if extension in ("m4a", "mov", "mp4", "mka", "mp3", "aac", "wav", "flac", "ogg", "opus", "aiff", "aif"):
        return extension, SOURCE_CONTAINERS[extension][1]
    if audio == "aac":
        return "m4a", "ipod"
    return "mka", "matroska"


def build(preset, video_path, info, work, advanced=None, *, audio_path=None, audio_info=None,
          audio_index=None, binary="ffmpeg", audio_kbps=None, automation=False, source_ext=None):
    advanced = advanced or {}
    v = next(iter(info["video"]),None)
    audios = (audio_info if audio_path else info)["audio"]
    a = next((s for s in audios if audio_index is None or s["index"]==audio_index),None)
    if audio_index is not None and a is None:
        raise MediaError("FORMAT_CHANGED")
    audio_only = preset in ("audio_mp3","audio_m4a")
    if audio_only and not a:
        raise MediaError("NO_AUDIO")
    if not v and not audio_only and (preset != "source_copy" or not a):
        raise MediaError("NO_MEDIA")
    audio_only = audio_only or v is None
    vlen = (v and v.get("durationMs")) or info["durationMs"]
    alen = (a and a.get("durationMs")) or (audio_info or info)["durationMs"]
    length = alen if audio_only else max(vlen,alen if a and preset!="gif_clip" else 0)
    args,start,duration = options(preset,advanced,length)
    clip = preset=="gif_clip" or bool({"startMs","endMs","durationMs"} & advanced.keys())
    if clip and not duration and not start:
        raise MediaError("PARAMETER")
    root = Path(work).resolve()
    token = uuid.uuid4().hex
    prefix = [str(binary),"-hide_banner","-nostdin","-n","-v","error","-nostats","-stats_period","0.5",
              "-progress","pipe:1"]
    def input_args(path,trim=True):
        if "://" in str(path):
            raise MediaError("PARAMETER")
        cut = (["-ss",f"{start/1000:.3f}"] + (["-t",f"{duration/1000:.3f}"] if duration else [])
               if clip and trim else [])
        demuxers = ["-format_whitelist", MEDIA_DEMUXERS if trim else "png_pipe,image2"] if automation else []
        return cut+["-protocol_whitelist","file,pipe",*demuxers,"-i",str(Path(path).resolve())]
    inputs = prefix+input_args(video_path)
    if audio_path and preset!="gif_clip":
        inputs += ["-isync","0"]+input_args(audio_path)
    common = ["-sn","-dn","-map_chapters","-1","-map_metadata","-1"]
    vm = ["-map",f"0:{v['index']}"] if v else []
    am = ["-map",f"{1 if audio_path else 0}:{a['index']}"] if a else ["-an"]
    reason = []
    strategy = "兼容重编码"
    ext = "mp4"
    fast = ["-movflags","+faststart"]
    vf = []
    width = height = None
    expected_video = expected_audio = None
    if not audio_only:
        dw,dh = v["width"]*(v["sar"] or 1),v["height"]
        if v["rotation"]%180:
            dw,dh = dh,dw
    def even(n):
        return max(2,math.floor(n/2+1e-8)*2)
    if preset=="gif_clip":
        ext = "gif"
        width = args["gifWidth"]
        height = max(1,round(width*dh/dw))
        filters = f"fps={args['fps']},scale={width}:{height}:flags=lanczos,setsar=1"
        palette = root/(token+".palette.png")
        first = inputs + vm + common + ["-vf",filters+",palettegen=stats_mode=diff","-frames:v","1",
                                         "-update","1","-f","image2",str(palette)]
        second = inputs + input_args(palette,False) + common + [
            "-filter_complex",f"[0:{v['index']}]{filters}[v];[v][1:v:0]paletteuse=dither=sierra2_4a[g]",
            "-map","[g]","-an","-loop","0","-f","gif"]
        commands = [first,second]
        expected_video = "gif"
    elif preset=="source_copy":
        suffix = source_ext or Path(video_path).suffix.lower().lstrip(".")
        extension = original_extension(info.get("container", ""), suffix, video=bool(v),
                                       audio_codec=a["codec"] if a else "")
        ext, muxer = source_copy_format(extension, v["codec"] if v else "", a["codec"] if a else "",
                                        separate=bool(audio_path))
        commands = [inputs+vm+am+common+["-c","copy"]+(fast if muxer in ("mp4", "ipod", "mov") else [])+
                    ["-f",muxer]]
        strategy,reason = "极速封装",["保留所选轨道的原始编码"]
        expected_video,expected_audio = v["codec"] if v else None,a["codec"] if a else None
    elif audio_only:
        copy = preset=="audio_m4a" and aac_ok(a) and not clip and audio_kbps is None
        ext = "mp3" if preset=="audio_mp3" else "m4a"
        if ext=="mp3":
            codec = ["-c:a","libmp3lame","-b:a",f"{audio_kbps or 320}k","-ar","44100","-ac","2","-id3v2_version","3","-f","mp3"]
        else:
            codec = (["-c:a","copy"] if copy else aac_args(audio_kbps or 192)) + fast + ["-f","ipod"]
        if copy:
            strategy,reason = "极速封装",["所选音轨已是兼容的 AAC"]
        commands = [inputs+am+common+["-vn"]+codec]
        expected_audio = "mp3" if ext=="mp3" else "aac"
    else:
        w,h = PRESETS[preset]["defaults"]["maxWidth"],PRESETS[preset]["defaults"]["maxHeight"]
        if dh>dw:
            w,h = h,w
        w,h = advanced.get("maxWidth",w),advanced.get("maxHeight",h)
        scale = min(1,w/dw,h/dh)
        width,height = even(dw*scale),even(dh*scale)
        fps = args["fps"]
        output_fps = fps if "fps" in advanced else min(v["fps"], fps)
        hdr = v["transfer"] in ("smpte2084","arib-std-b67")
        interlaced = v["field"] in ("tt","bb","tb","bt")
        checks = [(v["codec"]=="h264","视频编码需要转换"),
                  (v["profile"] in ("High","Main","Baseline","Constrained Baseline"),"视频规格需要转换"),
                  (0<v["level"]<=42 and v["pixel"]=="yuv420p","编码级别或像素格式需要转换"),
                  (v["field"] in ("","unknown","progressive"),"需要检查或转换场序"),
                  (not hdr and v["transfer"] in ("","unknown","bt709","smpte170m","bt470bg","iec61966-2-1","bt2020-10","gamma22","gamma28"),"需要转换或确认色彩"),
                  (v["sar"]==1 and not v["rotation"] and (width,height)==(v["width"],v["height"]),"需要调整显示尺寸"),
                  (0<v["fps"]<=fps and "fps" not in advanced,"需要调整帧率"),
                  (not clip and "videoKbps" not in advanced,"已选择剪辑或自定码率")]
        reason = [message for ok,message in checks if not ok]
        vcopy = preset=="mp4_hd" and not reason
        acopy = preset=="mp4_hd" and a and aac_ok(a) and not clip and audio_kbps is None
        if vcopy:
            strategy = "极速封装" if acopy or not a else "仅转换音轨"
            reason.append("画面符合高清预设" if strategy=="极速封装" else "画面可保留，声音需转换为 AAC")
        if vcopy and (not a or acopy):
            codec = ["-c","copy"]
        else:
            if interlaced:
                vf.append("bwdif=mode=send_frame")
            if hdr:
                if not v.get("primaries") or not v.get("space") or "unknown" in (v["primaries"],v["space"]):
                    raise MediaError("HDR")
                vf.extend(["zscale=t=linear:npl=100","format=gbrpf32le","zscale=p=bt709","tonemap=tonemap=hable","zscale=t=bt709:m=bt709:r=tv"])
            vf.extend([f"scale={width}:{height}:flags=lanczos","setsar=1","format=yuv420p"])
            if "fps" in advanced or v["fps"]>fps:
                vf.append(f"fps={fps}")
            chat = preset=="mp4_chat"
            codec = ["-c:v","copy"] if vcopy else ["-vf",",".join(vf),"-c:v","libx264","-preset","veryfast",
                                                   "-profile:v","main" if chat else "high","-pix_fmt","yuv420p"]
            if not vcopy:
                if (max(width,height)<=(1280 if chat else 1920) and min(width,height)<=(720 if chat else 1080)
                        and 0 < output_fps <= fps
                        and args.get("videoKbps",0)<=(14000 if chat else 50000)):
                    level = "3.1" if chat and output_fps <= 30 else "4.1" if output_fps <= 30 else "4.2"
                    codec += ["-level:v", level]
                if "videoKbps" in advanced:
                    rate = args["videoKbps"]
                    codec += ["-b:v",f"{rate}k","-maxrate",f"{rate}k","-bufsize",f"{2*rate}k"]
                elif chat:
                    codec += ["-b:v","1400k","-maxrate","1800k","-bufsize","3600k"]
                else:
                    codec += ["-crf","20","-maxrate","12M","-bufsize","24M"]
                if hdr:
                    codec += ["-color_primaries","bt709","-color_trc","bt709","-colorspace","bt709"]
            if a:
                codec += ["-c:a","copy"] if acopy else aac_args(audio_kbps or (96 if chat else 160))
        commands = [inputs+vm+am+common+codec+fast+["-f","mp4"]]
        expected_video,expected_audio = "h264","aac" if a else None
    output = root/(token+".part."+ext)
    commands[-1].append(str(output))
    return {"commands":commands,"output":str(output),"strategy":strategy,
            "reason":"，".join(reason) or ("已选择剪辑" if clip else "按所选预设输出"),
            "durationMs":duration,"startMs":start,"width":width,"height":height,
            "videoCodec":expected_video,"audioCodec":expected_audio,"automation":automation}


def aac_args(rate):
    return ["-c:a","aac","-profile:a","aac_low","-b:a",f"{rate}k","-ar","48000","-ac","2"]


def target_kbps(limit, duration_ms):
    if not duration_ms:
        raise MediaError("DURATION_UNKNOWN")
    return 8 * limit * 94 // (100 * duration_ms)


def target_plan(preset, source, info, work, limit, args, *, total=None):
    args = {**args, "automation": True}
    length = max(info["durationMs"], (args.get("audio_info") or {}).get("durationMs", 0))
    _, _, length = options(preset, {}, length)
    kbps = target_kbps(limit, length) if total is None else total
    audible = bool((args.get("audio_info") or info)["audio"])
    if preset == "gif_clip":
        # Short animations need enough pixels and frame cadence to remain legible.
        fps, width = (12, 480) if kbps >= 1200 else (8, 320) if kbps >= 450 else (5, 160)
        if kbps < 96:
            raise MediaError("SIZE_UNACHIEVABLE")
        plan = build(preset, source, info, work, {"gifWidth": width, "fps": fps}, **args)
        return plan, kbps
    if preset in ("audio_mp3", "audio_m4a"):
        rate = min(kbps, 320 if preset == "audio_mp3" else 192)
        if preset == "audio_mp3":
            rate = max((v for v in (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
                        if v <= rate), default=0)
        if rate < 32:
            raise MediaError("SIZE_UNACHIEVABLE")
        return build(preset, source, info, work, audio_kbps=rate, **args), rate
    audio = (96 if kbps >= 256 else 64) if audible else 0
    video = min(1400 if preset == "mp4_chat" else 12000, kbps - audio)
    if video < 160:
        raise MediaError("SIZE_UNACHIEVABLE")
    profile = {"videoKbps": video}
    if video < 1000:
        width, height, fps = (854, 480, 24) if video >= 500 else (640, 360, 20) if video >= 300 else (426, 240, 15)
        if info["video"] and info["video"][0]["height"] > info["video"][0]["width"]:
            width, height = height, width
        source_fps = info["video"][0]["fps"] if info["video"] else 0
        profile.update(maxWidth=width, maxHeight=height)
        if source_fps > fps:
            profile["fps"] = fps
    return build(preset, source, info, work, profile, audio_kbps=audio, **args), video + audio


def execute_target(preset, source, info, work, limits, ffprobe, control, emit, **args):
    limit = limits["targetBytes"]
    requested = preset
    if preset == "source_copy":
        preset = "mp4_chat"
    bitrate = None
    for attempt in range(2):
        control.check()
        plan, rate = target_plan(preset, source, info, work, limit, args, total=bitrate)
        available = limits["workBudgetBytes"] - sum(
            path.stat().st_size for path in Path(work).iterdir() if path.is_file())
        if available < limit + 512 * 1024:
            raise MediaError("TEMP_FULL")
        # Keep a margin for the last muxer packet and palette.
        plan["commands"][-1][-1:-1] = ["-fs", str(available - 512 * 1024)]
        emit("checkpoint", {"stage": "convert", "strategy": plan["strategy"], "reason": plan["reason"]})
        result = execute(plan, ffprobe, control, lambda data: emit("progress", data))
        if result["sizeBytes"] <= limit:
            note = "原画预设已调整为聊天 MP4 以满足体积上限" if requested != preset else None
            return result | {"effectivePresetId": preset, "deliveryNote": note}
        Path(result["path"]).unlink()
        bitrate = rate * limit * 94 // (100 * result["sizeBytes"])
    raise MediaError("SIZE_UNACHIEVABLE")


def execute(plan, ffprobe="ffprobe", control=None, progress=None):
    control = control or Control()
    output = Path(plan["output"])
    output.parent.mkdir(parents=True,exist_ok=True)
    for index,cmd in enumerate(plan["commands"]):
        control.check()
        parser = Progress(plan["durationMs"],index,len(plan["commands"]))
        try:
            process = subprocess.Popen(cmd,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                                       creationflags=NO_WINDOW)
        except OSError as exc:
            raise MediaError("ENGINE", raw=redact_diagnostic(exc)) from exc
        events = queue.Queue()
        tail = bytearray()
        def read_progress():
            for line in process.stdout:
                events.put(line.decode("utf-8","replace"))
            events.put(None)
        def read_errors():
            while chunk := process.stderr.read(4096):
                tail.extend(chunk)
                del tail[:-8192]
        threads = [threading.Thread(target=f,daemon=True) for f in (read_progress,read_errors)]
        for thread in threads:
            thread.start()
        try:
            while True:
                control.check()
                try:
                    line = events.get(timeout=.15)
                except queue.Empty:
                    continue
                if line is None:
                    break
                data = parser.feed(line)
                if progress and data:
                    progress(data)
            while process.poll() is None:
                control.check()
                control.event.wait(.05)
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            for thread in threads:
                thread.join()
            process.stdout.close()
            process.stderr.close()
        if process.returncode:
            error = tail.decode("utf-8", "replace").strip()
            summary = redact_diagnostic(error, tail=True) or f"FFmpeg exit {process.returncode}"
            raise MediaError(describe(Exception(error), "convert")["code"], raw=summary, raw_type="FFmpeg")
        if not parser.ended:
            summary = redact_diagnostic(tail.decode("utf-8", "replace"), tail=True)
            raise MediaError("CONVERT", raw=summary or "FFmpeg 未报告处理完成", raw_type="FFmpeg")
    control.check()
    actual = probe(output,ffprobe, automation=True) if plan.get("automation") else probe(output,ffprobe)
    for kind in ("video","audio"):
        streams = actual[kind]
        codec = plan[kind+"Codec"]
        if len(streams)!=int(codec is not None) or codec and streams[0]["codec"]!=codec:
            raise MediaError("DAMAGED")
    if plan["width"] and (actual["video"][0]["width"],actual["video"][0]["height"])!=(plan["width"],plan["height"]):
        raise MediaError("DAMAGED")
    fps = actual["video"][0]["fps"] if actual["video"] else 0
    tolerance = max(500,2000/fps if fps else 0)
    if plan["durationMs"] and abs(actual["durationMs"]-plan["durationMs"])>tolerance:
        raise MediaError("DAMAGED")
    return {"path":str(output),"sizeBytes":output.stat().st_size,"sha256":digest(output),
            "durationMs":actual["durationMs"],"strategy":plan["strategy"]}

