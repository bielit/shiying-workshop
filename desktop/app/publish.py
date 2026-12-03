import os
import re
import shutil
import unicodedata
from pathlib import Path

from shared.engine.download import digest
from shared.engine.errors import MediaError
from shared.engine.probe import probe

from .repository import uid, utc

RESERVED = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³]|CONIN\$|CONOUT\$)$", re.I)
TYPES = {".mp4": ("video", "video/mp4"), ".mkv": ("video", "video/x-matroska"),
         ".m4v": ("video", "video/mp4"), ".mov": ("video", "video/quicktime"),
         ".3gp": ("video", "video/3gpp"), ".3g2": ("video", "video/3gpp2"),
         ".flv": ("video", "video/x-flv"), ".ogv": ("video", "video/ogg"),
         ".mpeg": ("video", "video/mpeg"), ".mpg": ("video", "video/mpeg"),
         ".oga": ("audio", "audio/ogg"),
         ".webm": ("video", "video/webm"), ".avi": ("video", "video/x-msvideo"),
         ".ts": ("video", "video/mp2t"), ".ogg": ("audio", "audio/ogg"),
         ".opus": ("audio", "audio/ogg"), ".mka": ("audio", "audio/x-matroska"),
         ".aac": ("audio", "audio/aac"), ".wav": ("audio", "audio/wav"),
         ".flac": ("audio", "audio/flac"), ".aiff": ("audio", "audio/aiff"), ".aif": ("audio", "audio/aiff"),
         ".mp3": ("audio", "audio/mpeg"), ".m4a": ("audio", "audio/mp4"),
         ".gif": ("animation", "image/gif"), ".jpg": ("cover", "image/jpeg"),
         ".png": ("cover", "image/png"), ".webp": ("cover", "image/webp")}


def clean_name(title):
    title = unicodedata.normalize("NFC", title)
    title = re.sub(r'[<>:"/\\|?*#\x00-\x1f\x7f]', "_", title)
    title = "".join(ch for ch in title if unicodedata.category(ch) not in ("Cf", "Cs")).strip(" .")
    if RESERVED.fullmatch(title.split(".")[0].rstrip()):
        title = "_" + title
    return title or "拾影作品"


def utf16_length(text):
    return len(text.encode("utf-16-le")) // 2


def candidate(folder, title, suffix, index):
    tail = (f" ({index})" if index > 1 else "") + suffix
    limit = min(240 - utf16_length(str(folder)) - 1, 220) - utf16_length(tail)
    if limit < 8:
        raise MediaError("DESTINATION")
    while utf16_length(title) > limit:
        title = title[:-1]
    return folder / (title.rstrip(" .") + tail)


def commit(source, destination):
    # Windows rename is atomic and fails when the destination exists.
    if os.name == "nt":
        os.rename(source, destination)
    else:
        os.link(source, destination)


def publish(repo, job, attempt, path, folder, title, ffprobe, expected_hash=None, *,
            file_mime=None, original_extension=None):
    source = Path(path).resolve(strict=True)
    folder = Path(folder).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    category = "file" if file_mime is not None else "media"
    if category == "file":
        name = clean_name(title)
        suffix = Path(name).suffix
        if utf16_length(suffix) > 50:
            suffix = ""
        title = name[:-len(suffix)] if suffix else name
        kind, mime = "file", file_mime
    else:
        suffix = "." + original_extension if original_extension else source.suffix.lower()
        kind, mime = TYPES.get(suffix, (None, None))
    if not kind:
        raise MediaError("CONTAINER")
    if original_extension:
        if not expected_hash or not source.stat().st_size:
            raise MediaError("DAMAGED")
        if title.lower().endswith(suffix):
            title = title[:-len(suffix)]
    if kind in ("file", "cover") or original_extension:
        duration = None
    else:
        info = probe(source, str(ffprobe))
        if not info["video"] and not info["audio"]:
            raise MediaError("DAMAGED")
        if not info["video"] and kind == "video":
            kind, mime = "audio", mime.replace("video/", "audio/", 1)
        elif info["video"] and suffix == ".ogg":
            kind, mime = "video", "video/ogg"
        duration = info["durationMs"]
    sha = digest(source)
    if expected_hash and expected_hash != sha:
        raise MediaError("DAMAGED")
    size = source.stat().st_size
    # Always stage a copy. The shared workspace and user originals stay intact.
    stage = folder / (".shiying-" + uid() + ".pending")
    with source.open("rb") as original, stage.open("xb") as pending:
        shutil.copyfileobj(original, pending, 1024 * 1024)
        pending.flush()
        os.fsync(pending.fileno())
    if stage.stat().st_size != size or digest(stage) != sha:
        raise MediaError("DAMAGED")
    title = clean_name(title)[:240]
    index = 1
    while True:
        final = candidate(folder, title, suffix, index)
        if final.exists():
            index += 1
            continue
        intent = {"id": uid(), "kind": kind, "category": category, "path": str(final), "name": final.name, "mime": mime,
                  "sizeBytes": size, "durationMs": duration, "sha256": sha, "createdAt": utc()}
        if kind != "cover":
            repo.checkpoint(job, attempt, {"publish": intent})
        try:
            commit(stage, final)
        except FileExistsError:
            index += 1
            continue
        repo.finish_publish(job, attempt, intent, media_complete=kind != "cover")
        if os.name != "nt":
            stage.unlink()
        return intent
