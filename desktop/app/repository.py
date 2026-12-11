"""One serialized SQLite writer with durable job and publish transitions."""
import json
import os
import sqlite3
import stat
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock

from shared.engine.download import digest, file_signature

from .automation import SCHEMA
from .torrent_schema import DISPATCH_INDEX, TORRENT_SCHEMA

ACTIVE = ("probing", "downloading", "converting", "publishing", "pausing", "cancelling", "waiting_convert")
READY = ("queued", "retry_wait")
HISTORY_LIMIT = 20
SOURCE = "CASE WHEN a.id IS NOT NULL THEN 'automation' WHEN b.device IS NOT NULL THEN 'lan' ELSE 'desktop' END"
JOB_ROWS = f"""SELECT j.*,s.batch,s.kind,s.reference,s.label,b.device,{SOURCE} AS origin
    FROM jobs j JOIN sources s ON s.id=j.source JOIN batches b ON b.id=s.batch
    LEFT JOIN auto_runs a ON a.batch_id=b.id"""
FINISHED = ("completed", "cancelled", "failed")
PREVIEW_OPERATIONS = ("probe_url", "probe_file", "probe_local")
PARSE_OPERATIONS = (*PREVIEW_OPERATIONS, "test_connection")
JOB_SCHEMA_KEYS = ("jobId", "attempt", "batchId", "sourceId", "mediaId", "presetId",
                   "advanced", "state", "stage", "receivedBytes", "totalBytes", "percent",
                   "errorCode", "assetIds", "updatedAt", "videoId", "audioId", "cover")


def uid():
    return str(uuid.uuid4())


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def preview_snapshot(item):
    fields = ("id", "title", "author", "index", "durationMs", "selected", "label",
              "defaultVideo", "defaultAudio", "localCover", "sourceExt")
    snapshot = {key: item[key] for key in fields if key in item}
    for key, allowed in (
        ("qualities", ("id", "width", "height", "fps", "hasAudio", "estimatedBytes", "ext", "vcodec", "acodec", "directFile")),
        ("audioTracks", ("id", "language", "name", "channels", "kbps", "embedded", "ext", "acodec", "directFile")),
    ):
        snapshot[key] = [{name: track[name] for name in allowed if name in track}
                         for track in item.get(key, ())]
    return snapshot


class Conflict(Exception):
    pass


class Repository:
    def __init__(self, path, seal=lambda value: value, unseal=lambda value: value):
        self.lock = RLock()
        self.seal, self.unseal = seal, unseal
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout=5000")
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1, 2, 3, 4, 5):
            self.db.close()
            raise ValueError("任务记录版本不兼容，请更新直存")
        try:
            self.db.execute("PRAGMA journal_mode=WAL")
            if version < 3:
                self._legacy_schema()
            if version < 4:
                self._migrate_automation(Path(path))
            if version < 5:
                self._migrate_torrent(Path(path))
            with self.write() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE IF NOT EXISTS home_outcome (slot INTEGER PRIMARY KEY, job TEXT NOT NULL)")
                db.execute("""CREATE TABLE IF NOT EXISTS asset_fingerprints (
                    id TEXT PRIMARY KEY REFERENCES assets(id) ON DELETE CASCADE, signature TEXT NOT NULL)""")
                if not any(row["name"] == "last_failure_at" for row in db.execute("PRAGMA table_info(auto_login_limits)")):
                    db.execute("ALTER TABLE auto_login_limits ADD COLUMN last_failure_at REAL NOT NULL DEFAULT 0")
                    db.execute("UPDATE auto_login_limits SET last_failure_at=? WHERE locked_until=0", (time.time(),))
                torrent_columns = {row["name"] for row in db.execute("PRAGMA table_info(torrent_tasks)")}
                if torrent_columns:
                    if "wanted_done" not in torrent_columns:
                        db.execute("ALTER TABLE torrent_tasks ADD COLUMN wanted_done INTEGER")
                    db.execute(DISPATCH_INDEX)
        except BaseException:
            self.db.close()
            raise

    def _legacy_schema(self):
        self.db.executescript("""
            BEGIN;
            CREATE TABLE IF NOT EXISTS devices (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, token_key TEXT NOT NULL UNIQUE,
                digest BLOB NOT NULL, expires TEXT NOT NULL, revoked TEXT,
                permissions TEXT NOT NULL DEFAULT 'jobs,assets');
            CREATE TABLE IF NOT EXISTS batches (
                id TEXT PRIMARY KEY, device TEXT REFERENCES devices(id), idem TEXT,
                request_hash TEXT, options TEXT NOT NULL, created TEXT NOT NULL,
                UNIQUE(device, idem));
            CREATE TABLE IF NOT EXISTS sources (
                id TEXT PRIMARY KEY, batch TEXT NOT NULL REFERENCES batches(id),
                kind TEXT NOT NULL, label TEXT NOT NULL, reference BLOB NOT NULL,
                summary TEXT NOT NULL DEFAULT '{}');
            CREATE TABLE IF NOT EXISTS parse_history (
                source TEXT PRIMARY KEY REFERENCES sources(id),
                title TEXT NOT NULL, item_count INTEGER NOT NULL, items TEXT NOT NULL, created TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, source TEXT NOT NULL REFERENCES sources(id),
                media TEXT NOT NULL, variant TEXT NOT NULL, operation TEXT NOT NULL,
                state TEXT NOT NULL, stage TEXT NOT NULL DEFAULT 'queued',
                attempt INTEGER NOT NULL DEFAULT 0, version INTEGER NOT NULL DEFAULT 1,
                retries INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0,
                options TEXT NOT NULL, details TEXT NOT NULL DEFAULT '{}',
                updated TEXT NOT NULL, UNIQUE(source, media, variant));
            CREATE INDEX IF NOT EXISTS jobs_schedule ON jobs(state, next_at);
            CREATE TABLE IF NOT EXISTS checkpoints (
                job TEXT PRIMARY KEY REFERENCES jobs(id), attempt INTEGER NOT NULL,
                data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS assets (
                id TEXT PRIMARY KEY, job TEXT NOT NULL REFERENCES jobs(id),
                kind TEXT NOT NULL, path TEXT NOT NULL, name TEXT NOT NULL,
                mime TEXT NOT NULL, size INTEGER NOT NULL, duration INTEGER,
                sha256 TEXT NOT NULL, created TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'published', UNIQUE(job, kind));
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, job TEXT NOT NULL REFERENCES jobs(id),
                device TEXT, version INTEGER NOT NULL, data TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS events_device ON events(device,seq);
            COMMIT;
        """)
        if self.db.execute("PRAGMA user_version").fetchone()[0] < 3:
            with self.write() as db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("PRAGMA user_version").fetchone()[0] >= 3:
                    return
                if "category" not in {row[1] for row in db.execute("PRAGMA table_info(assets)")}:
                    db.execute("ALTER TABLE assets ADD COLUMN category TEXT NOT NULL DEFAULT 'media'")
                # Keep the original job ID for asset identity and the source for link lookup.
                db.execute("""CREATE TABLE assets_v3 (
                    id TEXT PRIMARY KEY, job TEXT NOT NULL,
                    kind TEXT NOT NULL, path TEXT NOT NULL, name TEXT NOT NULL,
                    mime TEXT NOT NULL, size INTEGER NOT NULL, duration INTEGER,
                    sha256 TEXT NOT NULL, created TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'published', category TEXT NOT NULL DEFAULT 'media',
                    source TEXT REFERENCES sources(id), UNIQUE(job, kind))""")
                db.execute("""INSERT INTO assets_v3
                    SELECT a.id,a.job,a.kind,a.path,a.name,a.mime,a.size,a.duration,a.sha256,
                           a.created,a.status,a.category,j.source
                    FROM assets a LEFT JOIN jobs j ON j.id=a.job""")
                db.execute("DROP TABLE assets")
                db.execute("ALTER TABLE assets_v3 RENAME TO assets")
                db.execute("PRAGMA user_version=3")

    def _migrate_automation(self, path):
        with self.write() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA user_version").fetchone()[0] >= 4:
                return
            # The writer prevents other commits while a separate read connection backs up v3.
            fd, name = tempfile.mkstemp(prefix=path.name + ".v3-", suffix=".backup", dir=path.parent)
            os.close(fd)
            backup = Path(name)
            try:
                with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(backup)) as target:
                    source.backup(target)
                    target.execute("PRAGMA journal_mode=DELETE")
                    if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        raise sqlite3.DatabaseError("SQLite backup integrity check failed")
            except BaseException:
                backup.unlink(missing_ok=True)
                raise
            for statement in SCHEMA:
                db.execute(statement)
            if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise sqlite3.IntegrityError("SQLite migration foreign key check failed")
            db.execute("PRAGMA user_version=4")

    def _migrate_torrent(self, path):
        with self.write() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA user_version").fetchone()[0] == 5:
                return
            fd, name = tempfile.mkstemp(prefix=path.name + ".v4-", suffix=".backup", dir=path.parent)
            os.close(fd)
            backup = Path(name)
            source_uri = path.resolve().as_uri() + "?mode=ro"
            try:
                with (closing(sqlite3.connect(source_uri, uri=True)) as source,
                      closing(sqlite3.connect(backup)) as target):
                    source.backup(target)
                    if (target.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete"
                            or target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]):
                        raise sqlite3.DatabaseError("SQLite backup integrity check failed")
            except BaseException:
                backup.unlink(missing_ok=True)
                raise
            for statement in TORRENT_SCHEMA:
                db.execute(statement)
            if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise sqlite3.IntegrityError("SQLite migration foreign key check failed")
            db.execute("PRAGMA user_version=5")

    @contextmanager
    def write(self):
        with self.lock, self.db:
            yield self.db

    def rows(self, sql, args=()):
        with self.lock:
            return [dict(row) for row in self.db.execute(sql, args)]

    def one(self, sql, args=()):
        rows = self.rows(sql, args)
        return rows[0] if rows else None

    def close(self):
        with self.lock:
            self.db.close()

    def submit(self, inputs, options, device=None, idem=None, request_hash=None):
        with self.write() as db:
            if device is not None:
                authorized = db.execute(
                    "SELECT 1 FROM devices WHERE id=? AND revoked IS NULL AND expires>?",
                    (device, utc())).fetchone()
                if not authorized:
                    raise PermissionError
                old = db.execute("SELECT id,request_hash FROM batches WHERE device=? AND idem=?",
                                 (device, idem)).fetchone()
                if old:
                    if old["request_hash"] != request_hash:
                        raise Conflict
                    return self._receipt(db, old["id"])
            batch = self.insert_batch(db, options, device, idem, request_hash)
            return self.insert_inputs(db, batch, inputs, options)

    @staticmethod
    def insert_batch(db, options, device=None, idem=None, request_hash=None):
        batch = uid()
        db.execute("INSERT INTO batches VALUES (?,?,?,?,?,?)",
                   (batch, device, idem, request_hash, dump(options), utc()))
        return batch

    def insert_inputs(self, db, batch, inputs, options):
        for kind, label, ref in inputs:
            source = uid()
            db.execute("INSERT INTO sources(id,batch,kind,label,reference) VALUES (?,?,?,?,?)",
                       (source, batch, kind, label, self.seal(ref)))
            operation = {"url": "probe_url", "local": "probe_local", "connection": "test_connection",
                         "file": "probe_file"}[kind]
            self._insert_job(db, source, "", "preview", operation, options | {"title": label})
        return self._receipt(db, batch)

    @staticmethod
    def _receipt(db, batch):
        return {"batchId": batch, "sourceIds": [r[0] for r in db.execute(
            "SELECT id FROM sources WHERE batch=? ORDER BY rowid", (batch,))], "state": "queued"}

    def _insert_job(self, db, source, media, variant, operation, options):
        job = uid()
        db.execute("""INSERT OR IGNORE INTO jobs
            (id,source,media,variant,operation,state,options,updated) VALUES (?,?,?,?,?,'queued',?,?)""",
                   (job, source, media, variant, operation, dump(options), utc()))
        if db.execute("SELECT changes()").fetchone()[0]:
            self._event(db, job)
            return job

    def enqueue(self, source, media, operation, options):
        with self.write() as db:
            return self._insert_job(db, source, media, uid(), operation, options)

    def enqueue_many(self, jobs):
        with self.write() as db:
            for source, media, operation, options in jobs:
                self._insert_job(db, source, media, uid(), operation, options)

    def job(self, job):
        return self.decode_job(self.one(JOB_ROWS + " WHERE j.id=?", (job,)))

    @staticmethod
    def decode_job(row):
        if row:
            row["options"] = json.loads(row["options"])
            row["details"] = json.loads(row["details"])
        return row

    def reference(self, row):
        return self.unseal(row["reference"])

    def candidates(self):
        return self.rows("""SELECT id,operation FROM jobs
            WHERE state IN ('queued','retry_wait') AND next_at<=? ORDER BY rowid""", (time.time(),))

    def claim(self, job, state, gate=None):
        with self.write() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.job(job)
            if (not row or row["state"] not in READY or row["next_at"] > time.time()
                    or gate is not None and not gate(db, row)):
                return None
            hits = db.execute("""UPDATE jobs SET state=?,stage=?,attempt=attempt+1,version=version+1,
                details='{}',updated=? WHERE id=? AND state IN ('queued','retry_wait') AND next_at<=?""",
                              (state, state, utc(), job, time.time())).rowcount
            if hits:
                self._event(db, job)
                return self.job(job)

    def _event(self, db, job):
        row = self.job(job)
        view = self.public(row)
        db.execute("INSERT INTO events(job,device,version,data) VALUES (?,?,?,?)",
                   (job, row["device"], row["version"], dump(view)))

    def change(self, job, attempt, *, state=None, stage=None, details=None,
               retries=None, next_at=None, expected=None):
        with self.write() as db:
            row = self.job(job)
            if not row or row["attempt"] != attempt or expected is not None and row["state"] not in expected:
                return False
            db.execute("""UPDATE jobs SET state=?,stage=?,details=?,retries=?,next_at=?,
                version=version+1,updated=? WHERE id=?""",
                       (state or row["state"], stage or row["stage"],
                        dump(row["details"] | (details or {})),
                        row["retries"] if retries is None else retries,
                        row["next_at"] if next_at is None else next_at, utc(), job))
            self._event(db, job)
            if (state in ("completed", "failed") and row["origin"] == "desktop"
                    and row["operation"] in PREVIEW_OPERATIONS):
                db.execute("INSERT OR REPLACE INTO home_outcome VALUES (1, ?)", (job,))
            return True

    def action(self, job, action, device=None):
        transitions = {
            "pause": {**dict.fromkeys(READY, "paused"), **dict.fromkeys(ACTIVE[:3] + ("waiting_convert",), "pausing")},
            "resume": {"paused": "queued"},
            "retry": dict.fromkeys(("failed", "cancelled", "retry_wait"), "queued"),
            "cancel": {**dict.fromkeys(READY + ("paused", "failed"), "cancelled"),
                       **dict.fromkeys(ACTIVE[:3] + ("waiting_convert", "pausing"), "cancelling")},
        }
        with self.lock:
            row = self.job(job)
            if not row:
                raise KeyError
            if device is not None and row["device"] != device:
                raise PermissionError
            new = transitions.get(action, {}).get(row["state"])
            if not new:
                raise Conflict
            self.change(job, row["attempt"], state=new, stage=new, next_at=0,
                        retries=0 if action == "retry" else None,
                        details={"errorCode": None, "errorMessage": None, "debug": None, "pauseReason": None}
                        if new == "queued" else None)
            return new

    def checkpoint(self, job, attempt, data):
        with self.write() as db:
            row = db.execute("SELECT data FROM checkpoints WHERE job=?", (job,)).fetchone()
            data = (json.loads(row[0]) if row else {}) | data
            db.execute("""INSERT INTO checkpoints VALUES (?,?,?) ON CONFLICT(job)
                DO UPDATE SET attempt=excluded.attempt,data=excluded.data""", (job, attempt, dump(data)))

    @staticmethod
    def _delete_job(db, job_id):
        db.execute("DELETE FROM checkpoints WHERE job=?", (job_id,))
        db.execute("DELETE FROM events WHERE job=?", (job_id,))
        return bool(db.execute("DELETE FROM jobs WHERE id=?", (job_id,)).rowcount)

    def delete_job(self, job_id):
        with self.write() as db:
            return self._delete_job(db, job_id)

    def clear_finished_jobs(self, *, exclude=()):
        with self.write() as db:
            ids = [row[0] for row in db.execute(
                "SELECT id FROM jobs WHERE state IN (?,?,?)", FINISHED) if row[0] not in exclude]
            for job_id in ids:
                self._delete_job(db, job_id)
            return ids

    def metadata(self, row, items, children=()):
        with self.write() as db:
            db.execute("UPDATE sources SET summary=? WHERE id=?", (dump({"count": len(items)}), row["source"]))
            if row["operation"] == "probe_url" and row["origin"] == "desktop" and items:
                snapshots = [preview_snapshot(item) for item in items]
                db.execute("""INSERT INTO parse_history VALUES (?,?,?,?,?) ON CONFLICT(source)
                    DO UPDATE SET title=excluded.title, item_count=excluded.item_count,
                                  items=excluded.items, created=excluded.created""",
                           (row["source"], snapshots[0]["title"], len(snapshots), dump(snapshots), utc()))
                db.execute("""DELETE FROM parse_history WHERE source IN
                    (SELECT h.source FROM parse_history h JOIN sources s ON s.id=h.source
                     JOIN batches b ON b.id=s.batch LEFT JOIN auto_runs a ON a.batch_id=b.id
                     WHERE b.device IS NULL AND a.id IS NULL
                     ORDER BY h.created DESC, h.rowid DESC LIMIT -1 OFFSET ?)""",
                           (HISTORY_LIMIT,))
            for item, options in children:
                self._insert_job(db, row["source"], item["id"], "phone",
                                 "download_and_convert", options)

    def recent_parses(self, *, include_items=False):
        items = ", h.items" if include_items else ""
        return self.rows(f"""SELECT h.source, h.title, h.item_count, h.created, s.label{items}
            FROM parse_history h JOIN sources s ON s.id=h.source JOIN batches b ON b.id=s.batch
            LEFT JOIN auto_runs a ON a.batch_id=b.id WHERE b.device IS NULL AND a.id IS NULL
            ORDER BY h.created DESC, h.rowid DESC LIMIT 20""")

    def parsed_source(self, source):
        row = self.one("""SELECT h.items,s.label,s.reference FROM parse_history h
            JOIN sources s ON s.id=h.source JOIN batches b ON b.id=s.batch
            LEFT JOIN auto_runs a ON a.batch_id=b.id
            WHERE h.source=? AND b.device IS NULL AND a.id IS NULL""", (source,))
        if row:
            row["items"] = json.loads(row["items"])
        return row

    def remove_parse(self, source=None):
        with self.write() as db:
            if source is None:
                db.execute("DELETE FROM parse_history")
            else:
                db.execute("DELETE FROM parse_history WHERE source=?", (source,))

    def finish_publish(self, job, attempt, intent, media_complete=True):
        with self.write() as db:
            row = self.job(job)
            if not row or row["attempt"] != attempt:
                return
            inserted = db.execute("""INSERT OR IGNORE INTO assets(id,job,kind,path,name,mime,size,duration,sha256,created,category,source)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (intent["id"], job, intent["kind"], intent["path"], intent["name"], intent["mime"],
                        intent["sizeBytes"], intent["durationMs"], intent["sha256"], intent["createdAt"],
                        intent.get("category", "media"), row["source"]))
            if inserted.rowcount:
                try:
                    info = Path(intent["path"]).stat()
                    expected = intent.get("fileSignature")
                    if (stat.S_ISREG(info.st_mode) and info.st_size == intent["sizeBytes"]
                            and (not expected or file_signature(info)[:4] == expected[:4])):
                        db.execute("INSERT INTO asset_fingerprints VALUES (?,?)",
                                   (intent["id"], dump(file_signature(info))))
                except OSError:
                    pass
            if media_complete:
                db.execute("""UPDATE jobs SET state='completed',stage='completed',
                    version=version+1,updated=?,details=json_set(details,'$.percent',100,'$.errorCode',NULL)
                    WHERE id=? AND attempt=?""", (utc(), job, attempt))
                self._event(db, job)

    def recover(self, *, defer_legacy=False):
        legacy, missing, changed = [], [], []
        for row in self.rows("""SELECT a.id,a.path,a.size,a.sha256,f.signature FROM assets a
            LEFT JOIN asset_fingerprints f ON a.id=f.id WHERE a.status='published'"""):
            try:
                info = Path(row["path"]).stat()
                intact = stat.S_ISREG(info.st_mode) and info.st_size == row["size"]
            except OSError:
                intact = False
            if not intact:
                missing.append((row["id"],))
            elif not row["signature"]:
                legacy.append(row)
            elif dump(file_signature(info)) != row["signature"]:
                changed.append(row)
        if missing:
            with self.write() as db:
                db.executemany("UPDATE assets SET status='missing' WHERE id=?", missing)
        self.verify_asset_fingerprints(changed)
        if not defer_legacy:
            self.verify_asset_fingerprints(legacy)
        for row in self.rows("""SELECT j.id,j.state,j.attempt,c.data
            FROM jobs j JOIN sources s ON s.id=j.source LEFT JOIN checkpoints c ON c.job=j.id
            LEFT JOIN auto_runs a ON a.batch_id=s.batch WHERE a.id IS NULL
            AND j.state IN ('probing','downloading','converting','publishing','pausing','cancelling','waiting_convert')"""):
            checkpoint = json.loads(row["data"] or "{}")
            intent = checkpoint.get("publish")
            try:
                if intent and Path(intent["path"]).stat().st_size == intent["sizeBytes"] \
                        and digest(Path(intent["path"])) == intent["sha256"]:
                    self.finish_publish(row["id"], row["attempt"], intent)
                    continue
            except OSError:
                pass
            state = "cancelled" if row["state"] == "cancelling" else "paused"
            self.change(row["id"], row["attempt"], state=state, stage=state,
                        details={"pauseReason": "上次中断"})
        return legacy if defer_legacy else []

    def verify_asset_fingerprints(self, rows, stop=None):
        for row in rows:
            if stop is not None and stop.is_set():
                return
            path = Path(row["path"])
            try:
                info = path.stat()
                signature = file_signature(info)
                intact = (stat.S_ISREG(info.st_mode) and info.st_size == row["size"]
                          and digest(path, stop=stop) == row["sha256"]
                          and file_signature(path.stat()) == signature)
            except OSError:
                intact = False
            if stop is not None and stop.is_set():
                return
            with self.write() as db:
                if intact:
                    db.execute("""INSERT OR REPLACE INTO asset_fingerprints
                        SELECT id,? FROM assets WHERE id=? AND path=? AND sha256=? AND status='published'""",
                               (dump(signature), row["id"], row["path"], row["sha256"]))
                else:
                    db.execute("""UPDATE assets SET status='missing'
                        WHERE id=? AND path=? AND sha256=? AND status='published'""",
                               (row["id"], row["path"], row["sha256"]))

    def public(self, row):
        opts, data = row["options"], row["details"]
        assets = self.rows("SELECT id FROM assets WHERE job=? AND status='published'", (row["id"],))
        values = opts | data | {"jobId": row["id"], "attempt": max(1, row["attempt"]),
                               "batchId": row["batch"], "sourceId": row["source"],
                               "mediaId": row["media"], "state": row["state"], "stage": row["stage"],
                               "updatedAt": row["updated"], "assetIds": [a["id"] for a in assets],
                               "presetId": opts.get("presetId", "mp4_hd")}
        return {key: values[key] for key in JOB_SCHEMA_KEYS if key in values}

    def snapshot(self, batch=None, device=None):
        args = (batch, device) if batch is not None else ()
        clause = "WHERE s.batch=? AND b.device=?" if batch is not None else ""
        return [self.decode_job(row) for row in self.rows(f"{JOB_ROWS} {clause} ORDER BY j.rowid DESC", args)]

    def latest_preview_error(self, history=None, jobs=None):
        outcome = self.one("SELECT job FROM home_outcome WHERE slot=1")
        if outcome:
            row = self.job(outcome["job"]) if jobs is None else jobs.get(outcome["job"])
            return self.preview_failure(row)
        # Recover the latest outcome for databases written before it was recorded separately.
        row = self.one("""SELECT j.id,j.version,j.state,j.details,j.updated FROM jobs j
            JOIN sources s ON j.source=s.id JOIN batches b ON s.batch=b.id
            LEFT JOIN auto_runs a ON a.batch_id=b.id
            WHERE j.operation IN (?,?,?) AND b.device IS NULL AND a.id IS NULL AND j.state IN ('completed','failed')
            ORDER BY j.updated DESC,j.rowid DESC LIMIT 1""", PREVIEW_OPERATIONS)
        if history is None:
            history = self.recent_parses()
        if row and (not history or row["updated"] >= history[0]["created"]):
            row["details"] = json.loads(row["details"])
            return self.preview_failure(row)
        return {}

    @staticmethod
    def preview_failure(row):
        if row and row["state"] == "failed":
            return row["details"] | {"jobId": row["id"], "version": row["version"]}
        return {}

    def assets(self, category=None):
        if category is None:
            return self.rows("SELECT * FROM assets WHERE status='published' ORDER BY created DESC,id DESC")
        return self.rows("""SELECT * FROM assets WHERE category=? AND status IN ('published','missing')
            ORDER BY created DESC,id DESC""", (category,))

    def asset_link(self, asset):
        row = self.one("""SELECT s.reference FROM assets a
            JOIN sources s ON s.id=a.source WHERE a.id=? AND a.category='file'""", (asset,))
        return self.reference(row) if row else ""

    def remove_file_history(self, asset):
        with self.write() as db:
            db.execute("DELETE FROM assets WHERE id=? AND category='file'", (asset,))
