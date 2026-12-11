"""Private file identities, durable publication and lease-aware reclamation."""
import hashlib
import mimetypes
import os
import re
import stat
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from shared.engine.download import digest, file_extension
from shared.engine.errors import MediaError
from shared.engine.file_types import TYPES
from shared.engine.filenames import clean_name

from ..config import DEFAULT_DOWNLOAD_FOLDER, relative_folder
from ..publish import commit
from ..repository import dump, uid
from .rules import MB, overlaps

ASSET_SUFFIX = re.compile(r"[a-z0-9]{1,16}")
WORK_NAME = re.compile(
    r"(?:[0-9a-f]{32}\.(?:part(?:\.\d+(?:\.json)?|\.[a-z0-9]{1,16})?|palette\.png|json\.tmp|sample)"
    r"|[0-9a-f]{64}\.(?:json|jpg|png|webp))"
)


def instant(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="milliseconds") if value is not None else None


def uuid_name(value):
    try:
        return str(UUID(value)) == value
    except (ValueError, TypeError, AttributeError):
        return False


def path_stat(path, *, directory=False, links=1):
    data = path.lstat()
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    if (not expected_type(data.st_mode) or getattr(data, "st_file_attributes", 0) & 0x400
            or not directory and data.st_nlink != links or path.resolve(strict=True) != path):
        raise MediaError("DESTINATION")
    return data


def count(db, now, metric, n=1):
    if n:
        db.execute("""INSERT INTO auto_counts VALUES (?,?,?) ON CONFLICT(local_day,metric)
            DO UPDATE SET count=count+excluded.count""",
                   (datetime.fromtimestamp(now).date().isoformat(), metric, n))


class AutoStore:
    def __init__(self, repo, root, settings, clock=time.time):
        self.repo, self.data, self.settings, self.clock = repo, Path(root).resolve(), settings, clock
        self.leases = Counter()
        self.next_sweep = 0
        setting = repo.one("SELECT params FROM auto_security WHERE id='temp_root'")
        name = setting["params"] if setting else "automation_temp"
        if name not in ("automation_temp", "automation_temp-private"):
            raise MediaError("DESTINATION")
        self.root = self.data / name
        if not setting and not self.safe():
            self.root = self.data / "automation_temp-private"
        if self.safe():
            with repo.write() as db:
                db.execute("INSERT OR IGNORE INTO auto_security(id,params) VALUES ('temp_root',?)", (self.root.name,))
            for part in ("work", "objects"):
                self.directory(self.root / part, create=True)

    def protected_paths(self, settings=None):
        if settings is None:
            with self.settings.lock:
                settings = self.settings.data.copy()
        paths = {row["id"]: row["path"] for row in settings["savedPaths"]}
        base = paths.get(settings["savedPathId"]) or settings["destination"]
        for location in (settings["destination"], *paths.values(), self.data / DEFAULT_DOWNLOAD_FOLDER,
                         self.data / "downloads",
                         self.data / "work", self.data / "covers", self.data / "secrets"):
            if location:
                yield location
        for rule in settings["suffixRules"]:
            value = rule["targetPath"]
            location = paths.get(value) or value or base
            yield location
            yield Path(location) / relative_folder(rule["subfolder"])
        for row in self.repo.rows("""SELECT path FROM assets UNION ALL
                SELECT json_extract(j.options,'$.destination') AS path FROM jobs j
                JOIN sources s ON s.id=j.source LEFT JOIN auto_runs a ON a.batch_id=s.batch
                WHERE a.id IS NULL"""):
            if row["path"]:
                yield row["path"]

    def validate_settings(self, proposed):
        if any(overlaps(path, self.root) for path in self.protected_paths(proposed)):
            raise MediaError("DESTINATION")

    def check_destination(self, path):
        if overlaps(path, self.root):
            raise MediaError("DESTINATION")

    def safe(self):
        try:
            self.validate_settings(None)
            current = self.root
            while True:
                try:
                    path_stat(current, directory=True)
                except FileNotFoundError:
                    pass
                if current == self.data:
                    break
                current = current.parent
            for part in ("work", "objects"):
                child = self.root / part
                try:
                    path_stat(child, directory=True)
                except FileNotFoundError:
                    pass
            return True
        except (MediaError, OSError, RuntimeError, TypeError, ValueError, KeyError):
            return False

    def directory(self, path, *, create=False):
        if not path.is_relative_to(self.root) or not self.safe():
            raise MediaError("DESTINATION")
        current = self.root
        for component in ("", *path.relative_to(self.root).parts):
            current /= component
            if create:
                current.mkdir(mode=0o700, exist_ok=True)
            path_stat(current, directory=True)
        return current

    def work(self, job, *, create=False):
        if not uuid_name(job):
            raise MediaError("DESTINATION")
        path = self.root / "work" / job
        if create:
            self.directory(path, create=True)
            for child in path.iterdir():
                if not WORK_NAME.fullmatch(child.name):
                    raise MediaError("DESTINATION")
                path_stat(child)
        return path

    def work_file(self, job, name, *, links=1):
        if not WORK_NAME.fullmatch(name):
            raise MediaError("DESTINATION")
        path = self.directory(self.work(job)) / name
        return path, path_stat(path, links=links)

    def asset_path(self, asset, *, exists=True, links=1):
        run, identity, extension = asset["run_id"], asset["id"], asset["extension"]
        if not uuid_name(run) or not uuid_name(identity) or not ASSET_SUFFIX.fullmatch(extension):
            raise MediaError("DESTINATION")
        relative = f"{run}/{identity}.{extension}"
        if asset["relative_path"] != relative:
            raise MediaError("DESTINATION")
        parent = self.root / "objects" / run
        if exists:
            self.directory(parent)
        return parent / f"{identity}.{extension}" if not exists else self.identity(
            parent / f"{identity}.{extension}", asset, links=links)

    @staticmethod
    def identity(path, asset, *, links=1):
        data = path_stat(path, links=links)
        if (str(data.st_dev) != asset["device"] or str(data.st_ino) != asset["inode"]
                or data.st_size != asset["size_bytes"]):
            raise MediaError("DAMAGED")
        return path

    def intact(self, asset, *, verify_digest=True):
        try:
            path = self.asset_path(asset)
            return not verify_digest or digest(path) == asset["sha256"]
        except (OSError, MediaError, ValueError):
            return False

    def assets(self, run=None, *, status="ready"):
        sql = "SELECT * FROM auto_assets WHERE status=?"
        args = (status,)
        if run is not None:
            sql += " AND run_id=?"
            args += (run,)
        return self.repo.rows(sql + " ORDER BY created_at,id", args)

    def prepare_asset(self, db, run, row, path, role, title, expires, result):
        work = self.work(row["id"])
        path = Path(path)
        if path.parent != work:
            raise MediaError("DESTINATION")
        path, data = self.work_file(row["id"], path.name)
        sha = digest(path)
        if result.get("sha256") and sha != result["sha256"]:
            raise MediaError("DAMAGED")
        extension = file_extension(result.get("filename") or path.name)
        if not ASSET_SUFFIX.fullmatch(extension):
            extension = "bin"
        mime = TYPES.get("." + extension, (None, None))[1]
        if result.get("filename"):
            mime = mimetypes.types_map.get("." + extension, "application/octet-stream")
        if mime is None:
            raise MediaError("CONTAINER")
        asset_id = uid()
        asset = {
            "id": asset_id, "run_id": run["id"], "media_id": row["media"], "role": role,
            "relative_path": f'{run["id"]}/{asset_id}.{extension}', "title": clean_name(title)[:240],
            "extension": extension, "mime": mime, "size_bytes": data.st_size,
            "duration_ms": result.get("durationMs"), "sha256": sha, "created_at": self.clock(),
            "expires_at": expires, "status": "staging", "device": str(data.st_dev), "inode": str(data.st_ino),
            "work_job": row["id"], "work_name": path.name,
        }
        columns = ",".join(asset)
        db.execute(f"INSERT INTO auto_assets({columns}) VALUES ({','.join('?' for _ in asset)})", tuple(asset.values()))
        return asset

    def move(self, asset):
        final = self.asset_path(asset, exists=False)
        self.directory(final.parent, create=True)
        try:
            data = final.lstat()
        except FileNotFoundError:
            source, _ = self.work_file(asset["work_job"], asset["work_name"])
            self.identity(source, asset)
            if digest(source) != asset["sha256"]:
                raise MediaError("DAMAGED")
            commit(source, final)
            data = final.lstat()
        if data.st_nlink == 2:
            # An interrupted POSIX link commit may still have the original staging name.
            source, _ = self.work_file(asset["work_job"], asset["work_name"], links=2)
            self.identity(source, asset, links=2)
            self.asset_path(asset, links=2)
            source.unlink()
        if not self.intact(asset):
            raise MediaError("DAMAGED")

    def mark_delete(self, db, run, *, expired=True):
        db.execute("UPDATE auto_assets SET status='deleting' WHERE run_id=? AND status IN ('ready','staging')",
                   (run,))
        if expired:
            db.execute("UPDATE auto_runs SET state='expired' WHERE id=? AND state='ready'", (run,))

    def drain(self):
        removed, pending = 0, 0
        if not self.safe():
            return {"deleted": 0, "pending": len(self.assets(status="deleting"))}
        for asset in self.assets(status="deleting"):
            if self.leases[asset["id"]]:
                pending += 1
                continue
            try:
                path = self.asset_path(asset)
                path.unlink()
                try:
                    path.parent.rmdir()
                except OSError:
                    pass
            except FileNotFoundError:
                pass
            except (OSError, MediaError, ValueError):
                pending += 1
                continue
            with self.repo.write() as db:
                db.execute("UPDATE auto_assets SET status='deleted' WHERE id=? AND status='deleting'", (asset["id"],))
            removed += 1
        return {"deleted": removed, "pending": pending}

    def cleanup_work(self, job):
        try:
            tr = self.directory(self.work(job))
            for path in tr.iterdir():
                if WORK_NAME.fullmatch(path.name):
                    path_stat(path)
                    path.unlink()
            tr.rmdir()
        except (OSError, MediaError):
            pass

    def usage(self):
        # Active job directories are covered by each run's reservation. Leftovers remain charged.
        objects = self.repo.one("SELECT coalesce(sum(size_bytes),0) AS bytes FROM auto_assets "
                                "WHERE status IN ('ready','deleting')")["bytes"]
        reserved = self.repo.one("SELECT coalesce(sum(reserved_bytes),0) AS bytes FROM auto_runs")["bytes"]
        leftovers = 0
        for row in self.repo.rows("""SELECT j.id FROM jobs j JOIN sources s ON s.id=j.source
                JOIN auto_runs a ON a.batch_id=s.batch WHERE a.reserved_bytes=0
                OR j.state IN ('completed','failed','cancelled')"""):
            try:
                for path in self.directory(self.work(row["id"])).iterdir():
                    if WORK_NAME.fullmatch(path.name):
                        leftovers += path_stat(path).st_size
            except (FileNotFoundError, MediaError, OSError):
                pass
        return objects + reserved + leftovers

    def sweep(self, *, force=False, reserve=0, protect=None):
        with self.repo.lock:
            now = self.clock()
            if not self.safe() or not force and now < self.next_sweep:
                return {"deleted": 0, "pending": 0}
            self.next_sweep = now + 60
            with self.repo.write() as db:
                for row in db.execute("""SELECT id FROM auto_runs
                        WHERE state IN ('ready','failed','rejected','cancelled') AND expires_at<=?""", (now,)):
                    self.mark_delete(db, row["id"])
            result = self.drain()
            quota = self.settings.automation()["tempQuotaMb"] * MB
            used = self.usage() + reserve
            for row in self.repo.rows("""SELECT a.run_id AS id FROM auto_assets a JOIN auto_runs r ON r.id=a.run_id
                    WHERE a.status='ready' AND r.state='ready' GROUP BY a.run_id
                    ORDER BY min(a.created_at),min(a.id)"""):
                if used <= quota:
                    break
                if row["id"] == protect:
                    continue
                with self.repo.write() as db:
                    self.mark_delete(db, row["id"])
                delta = self.drain()
                result["deleted"] += delta["deleted"]
                result["pending"] = delta["pending"]
                used = self.usage() + reserve
            return result

    def remove(self, asset_id=None):
        with self.repo.lock:
            with self.repo.write() as db:
                runs = db.execute("SELECT DISTINCT run_id FROM auto_assets WHERE status='ready'" +
                                  (" AND id=?" if asset_id is not None else ""),
                                  (asset_id,) if asset_id is not None else ()).fetchall()
                for run in runs:
                    self.mark_delete(db, run[0])
            return self.drain()

    def tighten_ttl(self, minutes):
        with self.repo.write() as db:
            db.execute("""UPDATE auto_runs SET expires_at=min(expires_at,coalesce(ready_at,created_at)+?)
                WHERE state IN ('ready','failed','rejected','cancelled') AND expires_at IS NOT NULL""", (minutes * 60,))
            db.execute("""UPDATE auto_assets SET expires_at=min(expires_at,
                (SELECT expires_at FROM auto_runs WHERE id=run_id))
                WHERE run_id IN (SELECT id FROM auto_runs WHERE state IN ('ready','failed','rejected','cancelled'))""")

    @contextmanager
    def open_asset(self, asset_id, *, run_id=None):
        with self.repo.lock:
            asset = self.repo.one("SELECT * FROM auto_assets WHERE id=? AND status='ready'", (asset_id,))
            if not asset or (run_id is not None and asset["run_id"] != run_id):
                raise KeyError(asset_id)
            if asset["expires_at"] <= self.clock():
                raise MediaError("ASSET_EXPIRED")
            path = self.asset_path(asset)
            stream = path.open("rb")
            try:
                data = os.fstat(stream.fileno())
                if (str(data.st_dev), str(data.st_ino), data.st_size, data.st_nlink) != (
                        asset["device"], asset["inode"], asset["size_bytes"], 1):
                    raise MediaError("DAMAGED")
                if hashlib.file_digest(stream, "sha256").hexdigest() != asset["sha256"]:
                    raise MediaError("DAMAGED")
                stream.seek(0)
            except BaseException:
                stream.close()
                raise
            self.leases[asset_id] += 1
        try:
            yield asset, stream
        finally:
            with self.repo.lock:
                stream.close()
                self.leases[asset_id] -= 1
                if not self.leases[asset_id]:
                    del self.leases[asset_id]
                    self.drain()

