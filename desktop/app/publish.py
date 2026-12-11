import errno
import os
import shutil
from pathlib import Path

from shared.engine.download import digest, file_signature
from shared.engine.errors import MediaError
from shared.engine.file_types import TYPES
from shared.engine.filenames import candidate, clean_name, utf16_length
from shared.engine.probe import probe

from .repository import uid, utc


MOVE_FALLBACK_ERRNOS = {errno.EXDEV, errno.EACCES, errno.EPERM, errno.EBUSY}
MOVE_FALLBACK_WINERRORS = {5, 17, 32, 33}  # access, volume, sharing, and lock violations


def commit(source, destination):
    # Windows rename is atomic and fails when the destination exists.
    if os.name == "nt":
        os.rename(source, destination)
    else:
        os.link(source, destination)


def can_copy_after_move_error(source, final, signature, error):
    if (error.errno not in MOVE_FALLBACK_ERRNOS
            and getattr(error, "winerror", None) not in MOVE_FALLBACK_WINERRORS):
        return False
    try:
        if file_signature(source.stat(follow_symlinks=False)) != signature:
            return False
    except OSError:
        return False
    try:
        return file_signature(final.stat(follow_symlinks=False))[:2] != signature[:2]
    except FileNotFoundError:
        return True
    except OSError:
        return False


def publish(repo, job, attempt, path, folder, title, ffprobe, expected_hash=None, *,
            file_mime=None, original_extension=None, consume=False, signature=None):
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
    info = source.stat()
    verified = consume and expected_hash and signature == file_signature(info)
    sha = expected_hash if verified else digest(source)
    if expected_hash and expected_hash != sha:
        raise MediaError("DAMAGED")
    size = info.st_size
    move = consume and info.st_nlink == 1 and info.st_dev == folder.stat().st_dev
    stage = folder / (".shiying-" + uid() + ".pending")
    staged = False
    index = 1
    try:
        while True:
            final = candidate(folder, title, suffix, index)
            if os.path.lexists(final):
                index += 1
                continue
            if (move or not staged) and file_signature(source.stat()) != file_signature(info):
                raise MediaError("DAMAGED")
            if not move and not staged:
                with source.open("rb") as original, stage.open("xb") as pending:
                    staged = True
                    shutil.copyfileobj(original, pending, 1024 * 1024)
                    pending.flush()
                    os.fsync(pending.fileno())
                if stage.stat().st_size != size or digest(stage) != sha:
                    raise MediaError("DAMAGED")
            intent = {"id": uid(), "kind": kind, "category": category, "path": str(final), "name": final.name,
                      "mime": mime, "sizeBytes": size, "durationMs": duration, "sha256": sha, "createdAt": utc()}
            checkpoint = intent | {"fileSignature": file_signature((source if move else stage).stat())}
            if kind != "cover":
                repo.checkpoint(job, attempt, {"publish": checkpoint})
            try:
                commit(source if move else stage, final)
            except FileExistsError:
                index += 1
                continue
            except OSError as exc:
                if move and can_copy_after_move_error(source, final, file_signature(info), exc):
                    move = False
                    continue
                raise
            repo.finish_publish(job, attempt, checkpoint, media_complete=kind != "cover")
            if move and os.name != "nt":
                source.unlink()
            return intent
    finally:
        if staged:
            stage.unlink(missing_ok=True)
