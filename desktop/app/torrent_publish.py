"""Publish verified selections independently of their private seeding copies."""
import ctypes
import hashlib
import json
import mimetypes
import os
import shutil
import stat
import time
from pathlib import Path
from uuid import UUID, uuid4, uuid5

from shared.engine.errors import MediaError

from .automation.rules import overlaps
from .automation.store import path_stat
from .publish import candidate, clean_name
from .torrent_policy import validate_manifest

SPACE_MARGIN = 32 * 1024**2


def checked_path(path, *, file=False, missing=False):
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts or (os.name == "nt" and path.drive.startswith("\\")):
        raise MediaError("DESTINATION")
    current = path
    for current in (*reversed(path.parents), path):
        try:
            info = current.lstat()
        except FileNotFoundError:
            if missing:
                continue
            raise
        directory = current != path or not file
        if not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode) or (
                getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise MediaError("DESTINATION")
    return path


def volume(path):
    while not path.exists():
        path = path.parent
    return path, path.stat().st_dev


def check_space(private, destination, private_need, publish_need, *, reserved=None):
    reserved = reserved or {}
    work, work_id = volume(private)
    target, target_id = volume(destination)
    if work_id == target_id:
        fits = shutil.disk_usage(target).free >= private_need + publish_need + SPACE_MARGIN + reserved.get(target_id, 0)
    else:
        fits = (shutil.disk_usage(work).free >= private_need + SPACE_MARGIN + reserved.get(work_id, 0)
                and shutil.disk_usage(target).free >= publish_need + SPACE_MARGIN + reserved.get(target_id, 0))
    if not fits:
        raise MediaError("DESTINATION", raw="磁力工作卷或发布卷剩余空间不足")


def _rename_exclusive(stage, target):
    if os.name == "nt":
        os.rename(stage, target)
    else:
        # renameat2 gives directories and files the same no-replacement semantics.
        libc = ctypes.CDLL(None, use_errno=True)
        rename = getattr(libc, "renameat2", None)
        if rename is None:
            raise MediaError("DESTINATION", raw="当前文件系统不支持无覆盖原子发布")
        rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
        if rename(-100, os.fsencode(stage), -100, os.fsencode(target), 1):
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))


def _identity(path):
    info = path.lstat()
    return [info.st_dev, info.st_ino]


def _copy(source, target, size):
    checked_path(source, file=True)
    path_stat(source)
    checked_path(target.parent)
    sha = hashlib.sha256()
    with source.open("rb") as original, target.open("xb") as output:
        if os.fstat(original.fileno()).st_size != size:
            raise MediaError("DAMAGED")
        remaining = size
        while remaining:
            data = original.read(min(remaining, 1024 * 1024))
            if not data:
                raise MediaError("DAMAGED")
            output.write(data)
            sha.update(data)
            remaining -= len(data)
        if original.read(1) or output.tell() != size:
            raise MediaError("DAMAGED")
        output.flush()
        os.fsync(output.fileno())
    return sha.hexdigest()


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class TorrentPublisher:
    def __init__(self, root, repo, check_destination=None, clock=time.time):
        self.root, self.repo, self.guard, self.clock = Path(root).absolute(), repo, check_destination, clock

    def destination(self, destination, *, create=False):
        try:
            target = checked_path(Path(destination), missing=True)
            # Check the root as well as its private descendants. An ancestor may
            # accept a collection as long as its final name stays outside them.
            protected = [self.root / name for name in ("secrets", "extensions", "torrents", "automation_temp")]
            if target.is_relative_to(self.root):
                parts = target.relative_to(self.root).parts
                if not parts or parts[0].casefold().startswith("automation_temp"):
                    raise MediaError("DESTINATION")
            if any(overlaps(target, path) for path in protected):
                raise MediaError("DESTINATION")
            if self.guard is not None:
                self.guard(target)
            if create:
                for path in (*reversed(target.parents), target):
                    if not path.exists():
                        checked_path(path.parent)
                        path.mkdir(exist_ok=True)
                    checked_path(path)
            return target
        except (OSError, TypeError, ValueError):
            raise MediaError("DESTINATION") from None

    def _plan(self, task, files, destination, multi):
        title = clean_name(task["title"])
        name = title if multi else files[0]["rel_path"].split("/")[-1]
        suffix = "" if multi else Path(name).suffix
        stem = name[:-len(suffix)] if suffix else name
        for index in range(1, 10_001):
            final = candidate(destination, stem, suffix, index)
            if not os.path.lexists(final):
                break
        else:
            raise MediaError("DESTINATION")
        assets = [{"index": f["file_index"], "source": f["rel_path"], "size": f["size_bytes"],
                   "rel": f["rel_path"].split("/", 1)[1] if multi else final.name} for f in files]
        validate_manifest([{"path": entry["rel"], "size": entry["size"]} for entry in assets])
        return {"final": final.name, "stage": f".shiying-torrent-{uuid4().hex}.pending",
                "destination": str(destination), "multi": multi, "title": title, "assets": assets}

    def _record(self, task_id, collection_id, plan, final):
        assets = plan["assets"]
        with self.repo.write() as db:
            db.execute("""INSERT OR IGNORE INTO torrent_collections
                VALUES (?,?,?,?,?,?,'published',?)""",
                       (collection_id, task_id, plan["title"], str(final), len(assets),
                        sum(asset["size"] for asset in assets), self.clock()))
            for item in assets:
                path = final / item["rel"] if plan["multi"] else final
                db.execute("""INSERT OR IGNORE INTO torrent_asset_files
                    VALUES (?,?,?,?,?,?,?,?,'published')""",
                           (str(uuid5(UUID(collection_id), str(item["index"]))), collection_id,
                            item["index"], item["rel"], str(path), item["size"], item["sha256"],
                            mimetypes.guess_type(path.name)[0] or "application/octet-stream"))
            db.execute("""UPDATE torrent_tasks SET content_state='published',error_code=NULL,error_message=NULL,
                          updated_at=? WHERE id=?""", (self.clock(), task_id))
            db.execute("DELETE FROM torrent_publish_intents WHERE task_id=?", (task_id,))

    @staticmethod
    def _clean_stage(stage, multi):
        if os.path.lexists(stage):
            checked_path(stage, file=not multi)
            if multi:
                shutil.rmtree(stage)
            else:
                stage.unlink()

    def publish(self, task, files, private, *, multi, reserved=None):
        task_id = task["id"]
        collection_id = str(uuid5(UUID(task_id), "torrent-collection"))
        existing = self.repo.one("SELECT * FROM torrent_publish_intents WHERE task_id=?", (task_id,))
        if existing and self.recover_intent(existing):
            return collection_id
        destination = self.destination(task["destination"])
        checked_path(private)
        check_space(private, destination, 0, sum(f["size_bytes"] for f in files), reserved=reserved)
        self.destination(destination, create=True)
        plan = self._plan(task, files, destination, multi)
        stage, final = destination / plan["stage"], destination / plan["final"]
        with self.repo.write() as db:
            db.execute("INSERT INTO torrent_publish_intents VALUES (?,?,?,?)",
                       (task_id, collection_id, json.dumps(plan), self.clock()))
        committed = False
        try:
            if multi:
                stage.mkdir()
            for item in plan["assets"]:
                output = stage / item["rel"] if multi else stage
                if multi:
                    output.parent.mkdir(parents=True, exist_ok=True)
                item["sha256"] = _copy(private / item["source"], output, item["size"])
            plan["identity"] = _identity(stage)
            with self.repo.write() as db:
                db.execute("UPDATE torrent_publish_intents SET payload_json=? WHERE task_id=?",
                           (json.dumps(plan), task_id))
            checked_path(destination)
            checked_path(stage, file=not multi)
            # Another process may claim a name between planning and commit.
            for index in range(2, 10_002):
                try:
                    _rename_exclusive(stage, final)
                    break
                except FileExistsError:
                    title = clean_name(task["title"]) if multi else files[0]["rel_path"].split("/")[-1]
                    suffix = "" if multi else Path(title).suffix
                    final = candidate(destination, title[:-len(suffix)] if suffix else title, suffix, index)
                    plan["final"] = final.name
                    if not multi:
                        plan["assets"][0]["rel"] = final.name
                    with self.repo.write() as db:
                        db.execute("UPDATE torrent_publish_intents SET payload_json=? WHERE task_id=?",
                                   (json.dumps(plan), task_id))
            else:
                raise MediaError("DESTINATION")
            committed = True
            self._record(task_id, collection_id, plan, final)
            return collection_id
        finally:
            if not committed:
                self._clean_stage(stage, multi)
                fixture = self.repo.one("SELECT * FROM torrent_publish_intents WHERE task_id=?", (task_id,))
                if fixture:
                    self.recover_intent(fixture)

    def recover_intent(self, row):
        plan = json.loads(row["payload_json"])
        destination = self.destination(plan["destination"])
        stage_name, final_name = plan["stage"], plan["final"]
        if (Path(stage_name).name != stage_name or not stage_name.startswith(".shiying-torrent-")
                or not stage_name.endswith(".pending") or Path(final_name).name != final_name):
            raise MediaError("DESTINATION")
        stage, final = destination / stage_name, destination / final_name
        if os.path.lexists(stage):
            self._clean_stage(stage, plan["multi"])
        elif plan.get("identity") and os.path.lexists(final):
            checked_path(final, file=not plan["multi"])
            if _identity(final) == plan["identity"]:
                validate_manifest([{"path": item["rel"], "size": item["size"]} for item in plan["assets"]])
                for item in plan["assets"]:
                    path = final / item["rel"] if plan["multi"] else final
                    checked_path(path, file=True)
                    if path.stat().st_size != item["size"] or _digest(path) != item["sha256"]:
                        raise MediaError("DAMAGED")
                self._record(row["task_id"], row["collection_id"], plan, final)
                return True
        with self.repo.write() as db:
            db.execute("DELETE FROM torrent_publish_intents WHERE task_id=?", (row["task_id"],))
        return False

    def check_collection_status(self, collection_id):
        files = self.repo.rows("SELECT * FROM torrent_asset_files WHERE collection_id=?", (collection_id,))
        changes = []
        for item in files:
            try:
                path = checked_path(item["abs_path"], file=True)
                status = "published" if path.stat().st_size == item["size_bytes"] else "missing"
            except (MediaError, OSError):
                status = "missing"
            changes.append((status, item["id"]))
        status = "missing" if any(state == "missing" for state, _ in changes) else "published"
        with self.repo.write() as db:
            db.executemany("UPDATE torrent_asset_files SET status=? WHERE id=? AND status!=?",
                           ((state, asset, state) for state, asset in changes))
            db.execute("UPDATE torrent_collections SET status=? WHERE id=? AND status!=?",
                       (status, collection_id, status))
        return self.repo.one("SELECT * FROM torrent_collections WHERE id=?", (collection_id,))
