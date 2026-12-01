"""One serialized SQLite writer with durable job and publish transitions."""
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock

from shared.engine.download import digest

ACTIVE = ("probing", "downloading", "converting", "publishing", "pausing", "cancelling", "waiting_convert")
READY = ("queued", "retry_wait")
HISTORY_LIMIT = 20
FINISHED = ("completed", "cancelled", "failed")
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
    fields = ("id", "title", "index", "durationMs", "selected", "label",
              "defaultVideo", "defaultAudio", "localCover")
    snapshot = {key: item[key] for key in fields if key in item}
    for key, allowed in (
        ("qualities", ("id", "width", "height", "fps", "hasAudio")),
        ("audioTracks", ("id", "language", "name", "channels", "kbps", "embedded")),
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
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout=5000")
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1, 2, 3):
            raise ValueError("任务记录版本不兼容，请更新拾影工坊")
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
        if version < 3:
            with self.write() as db:
                db.execute("BEGIN")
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
            batch = uid()
            db.execute("INSERT INTO batches VALUES (?,?,?,?,?,?)",
                       (batch, device, idem, request_hash, dump(options), utc()))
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
        row = self.one("""SELECT j.*,s.batch,s.kind,s.reference,s.label,b.device
            FROM jobs j JOIN sources s ON s.id=j.source JOIN batches b ON b.id=s.batch
            WHERE j.id=?""", (job,))
        if row:
            row["options"] = json.loads(row["options"])
            row["details"] = json.loads(row["details"])
        return row

    def reference(self, row):
        return self.unseal(row["reference"])

    def candidates(self):
        return self.rows("""SELECT id,operation FROM jobs
            WHERE state IN ('queued','retry_wait') AND next_at<=? ORDER BY rowid""", (time.time(),))

    def claim(self, job, state):
        with self.write() as db:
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
            if row["operation"] == "probe_url" and not row["device"] and items:
                snapshots = [preview_snapshot(item) for item in items]
                db.execute("""INSERT INTO parse_history VALUES (?,?,?,?,?) ON CONFLICT(source)
                    DO UPDATE SET title=excluded.title, item_count=excluded.item_count,
                                  items=excluded.items, created=excluded.created""",
                           (row["source"], snapshots[0]["title"], len(snapshots), dump(snapshots), utc()))
                db.execute("""DELETE FROM parse_history WHERE source IN
                    (SELECT source FROM parse_history ORDER BY created DESC, rowid DESC LIMIT -1 OFFSET ?)""",
                           (HISTORY_LIMIT,))
            for item, options in children:
                self._insert_job(db, row["source"], item["id"], "phone",
                                 "download_and_convert", options)

    def recent_parses(self):
        return self.rows("""SELECT h.source, h.title, h.item_count, h.created, s.label
            FROM parse_history h JOIN sources s ON s.id=h.source ORDER BY h.created DESC, h.rowid DESC""")

    def parsed_source(self, source):
        row = self.one("""SELECT h.items,s.label,s.reference FROM parse_history h
            JOIN sources s ON s.id=h.source WHERE h.source=?""", (source,))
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
            db.execute("""INSERT OR IGNORE INTO assets(id,job,kind,path,name,mime,size,duration,sha256,created,category,source)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (intent["id"], job, intent["kind"], intent["path"], intent["name"], intent["mime"],
                        intent["sizeBytes"], intent["durationMs"], intent["sha256"], intent["createdAt"],
                        intent.get("category", "media"), row["source"]))
            if media_complete:
                db.execute("""UPDATE jobs SET state='completed',stage='completed',
                    version=version+1,updated=?,details=json_set(details,'$.percent',100,'$.errorCode',NULL)
                    WHERE id=? AND attempt=?""", (utc(), job, attempt))
                self._event(db, job)

    def recover(self):
        for row in self.rows("SELECT * FROM assets WHERE status='published'"):
            try:
                intact = (Path(row["path"]).stat().st_size == row["size"]
                          and digest(Path(row["path"])) == row["sha256"])
            except OSError:
                intact = False
            if not intact:
                with self.write() as db:
                    db.execute("UPDATE assets SET status='missing' WHERE id=?", (row["id"],))
        for row in self.rows("""SELECT j.id,j.state,j.attempt,c.data
            FROM jobs j LEFT JOIN checkpoints c ON c.job=j.id
            WHERE j.state IN ('probing','downloading','converting','publishing','pausing','cancelling','waiting_convert')"""):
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
        with self.lock:
            ids = self.rows(f"""SELECT j.id FROM jobs j JOIN sources s ON j.source=s.id
                JOIN batches b ON b.id=s.batch {clause} ORDER BY j.rowid DESC""", args)
            return [self.job(item["id"]) for item in ids]

    def latest_preview_error(self):
        row = self.one("""SELECT j.state,j.details FROM jobs j
            JOIN sources s ON j.source=s.id JOIN batches b ON s.batch=b.id
            WHERE j.operation='probe_url' AND b.device IS NULL AND j.state IN ('completed','failed')
            ORDER BY j.updated DESC,j.rowid DESC LIMIT 1""")
        return json.loads(row["details"]) if row and row["state"] == "failed" else {}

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
