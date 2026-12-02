import json
import subprocess
from fractions import Fraction
from pathlib import Path

from .errors import MediaError, redact_diagnostic
from .policy import check_mp4

NO_WINDOW = getattr(subprocess,"CREATE_NO_WINDOW",0)
MEDIA_DEMUXERS = "mov,matroska,webm,mp3,aac,wav,flac,ogg,mpegts,mpeg,avi,flv,asf,aiff,gif"


def ratio(value, default=0):
    try:
        return float(Fraction(str(value).replace(":","/")))
    except (ValueError,ZeroDivisionError):
        return default


def parse(info, *, precise=False):
    fmt = info.get("format",{})
    duration = round(1000*ratio(fmt.get("duration")))
    if precise:
        from .extract import duration_ms
        duration = duration_ms(fmt.get("duration"), precise=True)
    result = {"container":fmt.get("format_name",""),"durationMs":duration,
              "video":[],"audio":[],"pictures":[]}
    for s in info.get("streams",[]):
        common = {"index":s["index"],"codec":s.get("codec_name",""),"profile":s.get("profile",""),
                  "durationMs":round(1000*ratio(s.get("duration"))),"startMs":round(1000*ratio(s.get("start_time")))}
        if s.get("disposition",{}).get("attached_pic"):
            result["pictures"].append(common)
        elif s["codec_type"]=="video":
            rotation = next((r["rotation"] for r in s.get("side_data_list",[]) if "rotation" in r),
                            s.get("tags",{}).get("rotate",0))
            result["video"].append({**common,"level":s.get("level",-1),"pixel":s.get("pix_fmt",""),
                                    "width":s["width"],"height":s["height"],"sar":ratio(s.get("sample_aspect_ratio"),1),
                                    "rotation":int(rotation)%360,"field":s.get("field_order","unknown"),
                                    "transfer":s.get("color_transfer","unknown"),"primaries":s.get("color_primaries"),
                                    "space":s.get("color_space"),"fps":ratio(s.get("avg_frame_rate")) or ratio(s.get("r_frame_rate"))})
        elif s["codec_type"]=="audio":
            result["audio"].append({**common,"channels":s.get("channels",0),"rate":int(s.get("sample_rate") or 0),
                                    "language":s.get("tags",{}).get("language","und")})
    result["silent"] = not result["audio"]
    return result


def probe(path, binary="ffprobe", *, timeout=60, automation=False):
    path = Path(path).resolve()
    if not path.is_file():
        raise MediaError("MISSING_FILE")
    with path.open("rb") as src:
        check_mp4(src)
    try:
        formats = ["-format_whitelist", MEDIA_DEMUXERS] if automation else []
        result = subprocess.run([binary,"-v","error","-protocol_whitelist","file,pipe",*formats,"-show_format",
                                 "-show_streams","-of","json",str(path)],capture_output=True,
                                creationflags=NO_WINDOW,timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MediaError("ENGINE", raw=redact_diagnostic(exc)) from exc
    if result.returncode:
        error = result.stderr.decode("utf-8", "replace")
        raise MediaError("DAMAGED", raw=redact_diagnostic(error, tail=True) or f"FFprobe exit {result.returncode}",
                         raw_type="FFprobe")
    return parse(json.loads(result.stdout), precise=automation)

