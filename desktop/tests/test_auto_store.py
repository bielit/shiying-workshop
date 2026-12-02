import hashlib
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from desktop.app.config import Settings, prepare_data
from desktop.app.publish import publish
from desktop.app.repository import Conflict, Repository, dump
from desktop.app.service import EngineService
from shared.engine.download import digest
from shared.engine.errors import MediaError


URL = "https://example.invalid/object.bin"


class MemorySecrets:
    def __init__(self):
        self.values = {}

    def read(self, key):
        return self.values.get(key, "")

    def write(self, key, value):
        self.values[key] = value

    def clear(self, key):
        self.write(key, "")


class FileWorker:
    def __init__(self):
        self.started = threading.Event()
        self.stopped = threading.Event()
        self.wait_for_cancel = False
        self.size = 12

    def run(self, job, attempt, payload, emit, command, force):
        if self.wait_for_cancel:
            self.started.set()
            deadline = time.monotonic() + 4
            while not command() and not force.is_set() and time.monotonic() < deadline:
                time.sleep(.01)
            self.stopped.set()
            return "done", {"state": "cancelled" if command() == "cancel" else "paused"}
        if payload["operation"] == "probe_file":
            return "done", {"state": "completed",
                            "result": {"filename": "object.bin", "extension": "bin",
                                       "mime": "application/octet-stream", "sizeBytes": self.size,
                                       "supportsMultiThread": False}}
        path = Path(payload["workDir"]) / job / (uuid4().hex + ".part")
        with path.open("xb") as out:
            out.write(job.encode()[:min(self.size, 36)])
            out.truncate(self.size)
        return "done", {"state": "completed", "result": {
            "path": str(path), "filename": "object.bin", "mime": "application/octet-stream",
            "sizeBytes": self.size, "sha256": digest(path),
        }}


def restore_old_schema(repo, version):
    # Model an actual older schema, which contains none of the automation tables.
    with repo.write() as db:
        for table in ("auto_assets", "auto_requests", "auto_runs", "auto_keys",
                      "auto_security", "auto_login_limits", "auto_counts"):
            db.execute("DROP TABLE " + table)
        if version == 2:
            db.execute("ALTER TABLE assets RENAME TO prior_assets")
            db.execute("""CREATE TABLE assets(
                id TEXT PRIMARY KEY, job TEXT NOT NULL REFERENCES jobs(id),
                kind TEXT NOT NULL, path TEXT NOT NULL, name TEXT NOT NULL, mime TEXT NOT NULL,
                size INTEGER NOT NULL, duration INTEGER, sha256 TEXT NOT NULL, created TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'published', category TEXT NOT NULL DEFAULT 'media', UNIQUE(job,kind))""")
            db.execute("""INSERT INTO assets SELECT id,job,kind,path,name,mime,size,duration,sha256,
                created,status,category FROM prior_assets""")
            db.execute("DROP TABLE prior_assets")
        db.execute(f"PRAGMA user_version={version}")


class AutoStoreTests(unittest.TestCase):
    def setUp(self):
        base = Path(os.environ.get("SHIYING_DATA_DIR") or tempfile.gettempdir())
        base.mkdir(parents=True, exist_ok=True)
        directory = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.secret = MemorySecrets()
        self.worker = FileWorker()
        self.now = 1_800_000_000.0
        self.service = None

    def start(self, *, autostart=False):
        prepare_data(self.root)
        self.service = EngineService(self.root, secrets=(self.secret, lambda data, **kw: data),
                                     host=self.worker, clock=lambda: self.now, autostart=autostart)
        self.addCleanup(self.stop_instance, self.service)
        return self.service

    def stop_instance(self, svc):
        if self.service is svc:
            svc.close()
            self.service = None

    def order(self, ext="", **kw):
        return self.service.deliver({"url": URL + ext, "sourceType": "file"}, **kw)

    def run_id(self, order):
        return self.service.repo.one("SELECT run_id FROM auto_requests WHERE id=?", (order["jobId"],))["run_id"]

    def dispatch_until(self, order, state):
        end = time.monotonic() + 8
        while time.monotonic() < end:
            self.service.scheduler.dispatch()
            view = self.service.get_auto_job(order["jobId"])
            if view["state"] == state:
                return view
            if view["state"] in ("failed", "rejected", "cancelled", "completed"):
                self.fail(view)
            time.sleep(.02)
        self.fail(self.service.get_auto_job(order["jobId"]))

    def asset(self, order):
        return self.dispatch_until(order, "completed")["result"]["assets"][0]

    def sentinel(self, repo):
        folder = self.root / "downloads"
        folder.mkdir(exist_ok=True)
        stage = self.root / (uuid4().hex + ".bin")
        stage.write_bytes(b"persistent manual collection")
        receipt = repo.submit([("file", "source", URL)], {})
        job = repo.enqueue(receipt["sourceIds"][0], "", "download_file", {})
        claim = repo.claim(job, "downloading")
        asset = publish(repo, job, claim["attempt"], stage, folder, "sentinel.bin", None,
                        file_mime="application/octet-stream")
        return job, asset["id"], Path(asset["path"]), hashlib.sha256(stage.read_bytes()).hexdigest()

    def test_v2_and_v3_backups_preserve_device_and_manual_asset(self):
        for version in (2, 3):
            with self.subTest(version=version):
                db_path = self.root / f"v{version}.sqlite"
                repo = Repository(db_path)
                job, asset, path, sha = self.sentinel(repo)
                with repo.write() as db:
                    db.execute("INSERT INTO devices(id,name,token_key,digest,expires) VALUES (?,?,?,?,?)",
                               ("device", "phone", "lookup", b"fake", "2099"))
                restore_old_schema(repo, version)
                previous = set(self.root.glob(db_path.name + ".v3-*.backup"))
                repo.close()
                upgraded = Repository(db_path)
                try:
                    self.assertEqual(upgraded.one("PRAGMA user_version")["user_version"], 4)
                    self.assertEqual(upgraded.rows("PRAGMA foreign_key_check"), [])
                    self.assertEqual(upgraded.one("SELECT name FROM devices")["name"], "phone")
                    self.assertTrue(upgraded.delete_job(job))
                    self.assertEqual(upgraded.asset_link(asset), URL)
                    self.assertEqual(upgraded.assets("file")[0]["sha256"], sha)
                    self.assertEqual(digest(path), sha)
                finally:
                    upgraded.close()
                backup, = set(self.root.glob(db_path.name + ".v3-*.backup")) - previous
                with closing(sqlite3.connect(backup)) as original:
                    self.assertEqual(original.execute("PRAGMA user_version").fetchone()[0], 3)
                    self.assertEqual(original.execute("SELECT id,sha256 FROM assets").fetchone(), (asset, sha))
                    self.assertIsNone(original.execute("SELECT 1 FROM sqlite_master WHERE name='auto_runs'").fetchone())
                Repository(db_path).close()
                self.assertEqual(set(self.root.glob(db_path.name + ".v3-*.backup")) - previous, {backup})

    def test_unknown_version_and_failed_foreign_key_check(self):
        path = self.root / "failure.sqlite"
        Repository(path).close()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("PRAGMA user_version=5")
        before = digest(path)
        with self.assertRaises(ValueError):
            Repository(path)
        self.assertEqual(digest(path), before)
        repo = Repository(self.root / "invalid.sqlite")
        db_path = self.root / "invalid.sqlite"
        restore_old_schema(repo, 3)
        repo.close()
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("INSERT INTO batches VALUES ('broken','missing',NULL,NULL,'{}','2000')")
        with self.assertRaises(sqlite3.IntegrityError):
            Repository(db_path)
        with closing(sqlite3.connect(db_path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='auto_runs'").fetchone())

    def test_desktop_history_error_and_home_are_source_filtered(self):
        svc = self.start()
        repo = svc.repo
        item = {"id": "clip", "title": "desktop", "selected": True}
        for _ in range(21):
            receipt = repo.submit([("url", "desktop", URL)], {})
            row = repo.snapshot()[0]
            self.assertEqual(row["origin"], "desktop")
            repo.metadata(row, [item])
        desktop_job = repo.snapshot()[0]
        repo.change(desktop_job["id"], 0, state="failed", details={"errorMessage": "desktop error"})
        robot = svc.inspect({"url": URL, "waitSeconds": 0})
        auto = repo.snapshot()[0]
        self.assertEqual(auto["origin"], "automation")
        repo.metadata(auto, [item | {"title": "robot"}])
        repo.change(auto["id"], 0, state="failed", details={"errorMessage": "robot error"})
        self.assertEqual(len(repo.recent_parses()), 20)
        self.assertTrue(all(r["title"] == "desktop" for r in repo.recent_parses()))
        self.assertEqual(repo.latest_preview_error()["errorMessage"], "desktop error")
        self.assertNotIn(auto["id"], {r["id"] for r in svc.sync()["snapshot"]["jobs"]})
        self.assertEqual(svc.get_auto_job(robot["jobId"])["preview"], None)

    def test_atomic_join_and_independent_cancellation(self):
        svc = self.start()
        self.worker.wait_for_cancel = True
        idem = str(uuid4())
        first = self.order(idempotency_key=idem)
        self.assertEqual(self.order(idempotency_key=idem)["jobId"], first["jobId"])
        with self.assertRaises(Conflict):
            self.order("?different=1", idempotency_key=idem)
        svc.scheduler.dispatch()
        self.assertTrue(self.worker.started.wait(3))
        second = self.order()
        self.assertNotEqual(first["jobId"], second["jobId"])
        self.assertEqual(self.run_id(first), self.run_id(second))
        self.assertEqual(svc.cancel_auto_job(first["jobId"])["state"], "cancelled")
        self.assertFalse(self.worker.stopped.is_set())
        self.assertIn(svc.cancel_auto_job(second["jobId"])["state"], ("cancelling", "cancelled"))
        self.assertTrue(self.worker.stopped.wait(3))
        self.dispatch_until(second, "cancelled")
        self.assertEqual(svc.repo.one("SELECT reserved_bytes FROM auto_runs")["reserved_bytes"], 0)

    def test_authentication_scopes_epoch_and_filtered_store(self):
        svc = self.start()
        with svc.repo.write() as db:
            for key in "ab":
                db.execute("INSERT INTO auto_keys(id,name,kind,created_at) VALUES (?,?,?,?)",
                           (key, key, "bot", self.now))
        public_a = self.order(key_id="a")
        public_b = self.order(key_id="b")
        self.assertEqual(self.run_id(public_a), self.run_id(public_b))
        with self.assertRaises(KeyError):
            svc.get_auto_job(public_a["jobId"], key_id="b")
        cookies = ("# Netscape HTTP Cookie File\n"
                   "#HttpOnly_.x.com\tTRUE\t/\tTRUE\t0\tauth_token\tfake-x\n"
                   ".example.invalid\tTRUE\t/\tTRUE\t0\tother\tfake-other\n")
        self.assertEqual(svc.import_cookies(cookies), {"x.com": 1})
        self.assertNotIn("fake-other", self.secret.read("cookies.dpapi"))
        self.assertIn("#HttpOnly_.x.com", self.secret.read("cookies.dpapi"))
        # A previously saved unfiltered file is also filtered at the read and export boundary.
        self.secret.write("cookies.dpapi", cookies)
        exported = self.root / "export.txt"
        self.assertTrue(svc.export_cookies(exported))
        self.assertNotIn("fake-other", exported.read_text(encoding="utf-8"))
        body = {"url": "https://x.com/test/status/123/video/2", "waitSeconds": 0}
        a, b = [svc.inspect(body, key_id=key) for key in ("a", "b")]
        self.assertNotEqual(self.run_id(a), self.run_id(b))
        for suffix in ("/video/3",):
            c = svc.inspect({"url": "https://x.com/test/status/123" + suffix, "waitSeconds": 0}, key_id="a")
            self.assertNotEqual(self.run_id(a), self.run_id(c))
        svc.import_cookies(cookies)
        self.assertNotEqual(self.run_id(a), self.run_id(svc.inspect(body, key_id="a")))
        self.assertNotIn("status/123", dump(svc.repo.rows("SELECT spec_json FROM auto_runs")))

    def test_cache_cooldown_tamper_and_expiry(self):
        svc = self.start()
        order = self.order()
        original = self.asset(order)
        again = self.order()
        self.assertTrue(again["reused"])
        self.assertEqual(again["result"]["assets"][0]["assetId"], original["assetId"])
        self.assertEqual(again["result"]["assets"][0]["assetExpiresAt"], original["assetExpiresAt"])
        path = Path(original["localPath"])
        path.write_bytes(b"z" * original["sizeBytes"])
        fresh = self.order()
        self.assertNotEqual(self.run_id(order), self.run_id(fresh))
        self.assertNotEqual(self.asset(fresh)["sha256"], original["sha256"])
        self.now += 601
        fresh2 = self.order()
        self.assertNotEqual(self.run_id(fresh2), self.run_id(fresh))
        self.now += 3600
        svc.automation.files.sweep(force=True)
        self.assertEqual(svc.get_auto_job(fresh["jobId"])["error"]["code"], "ASSET_EXPIRED")

    def test_quota_ttl_and_read_lease_leave_manual_asset_intact(self):
        svc = self.start()
        job, mid, path, sha = self.sentinel(svc.repo)
        self.worker.size = 35_000_000
        assets = []
        orders = []
        for number in range(3):
            order = self.order(f"?id={number}")
            orders.append(order)
            assets.append(self.asset(order))
            self.now += 1
        first = assets[0]
        with svc.open_auto_asset(first["assetId"], job_id=orders[0]["jobId"]) as (_, stream):
            svc.update_auto_settings({"tempQuotaMb": 100}, 0)
            self.assertTrue(Path(first["localPath"]).is_file())
            with self.assertRaises(KeyError):
                with svc.open_auto_asset(first["assetId"]):
                    pass
            self.assertEqual(len(stream.read(12)), 12)
            self.assertFalse(Path(assets[1]["localPath"]).exists())
            self.assertTrue(Path(assets[2]["localPath"]).is_file())
        self.assertFalse(Path(first["localPath"]).exists())
        svc.clear_finished_jobs()
        self.assertIsNone(svc.repo.job(job))
        self.now += 60
        svc.update_auto_settings({"ttlMinutes": 1}, 1)
        self.assertFalse(Path(assets[2]["localPath"]).exists())
        self.assertEqual(svc.clear_auto_assets()["pending"], 0)
        self.assertEqual(svc.repo.assets("file")[0]["id"], mid)
        self.assertEqual(digest(path), sha)

    def test_destination_overlap_tampered_relative_name_and_hardlink(self):
        svc = self.start()
        folder = svc.automation.files.root
        for path in (folder / "objects", self.root):
            with self.assertRaises(MediaError):
                svc.update_settings({"destination": str(path)})
        with self.assertRaises(MediaError):
            svc.update_settings({"suffixRules": [
                {"id": "escape", "extensions": ["*"], "targetPath": str(folder), "subfolder": "x"}]})
        order = self.order()
        asset = self.asset(order)
        obj = Path(asset["localPath"])
        external = self.root / "downloads" / "outside.bin"
        os.link(obj, external)
        initial = digest(external)
        result = svc.delete_auto_asset(asset["assetId"])
        self.assertEqual(result["pending"], 1)
        self.assertEqual(digest(external), initial)
        self.assertTrue(obj.is_file())
        with svc.repo.write() as db:
            db.execute("UPDATE auto_assets SET relative_path='../downloads/outside.bin' WHERE id=?",
                       (asset["assetId"],))
        svc.automation.files.sweep(force=True)
        self.assertTrue(obj.is_file())
        self.assertEqual(digest(external), initial)

    def test_legacy_overlap_chooses_private_root_or_pauses(self):
        prepare_data(self.root)
        settings = Settings(self.root / "settings.json")
        settings.update(destination=str(self.root / "automation_temp"))
        svc = self.start()
        self.assertEqual(svc.automation.files.root.name, "automation_temp-private")
        svc.settings.update(destination=str(self.root))
        with self.assertRaisesRegex(MediaError, "保存|目录|位置|地址"):
            self.order()
        self.assertEqual(svc.clear_auto_assets()["deleted"], 0)

    def test_restart_requeues_and_preserves_attempt_without_reviving_cancelled_order(self):
        svc = self.start()
        active, cancelled = self.order("?active"), self.order("?cancelled")
        auto = svc.automation
        row = auto._run_jobs(svc.repo.one("SELECT * FROM auto_runs WHERE id=?", (self.run_id(active),)))[0]
        claimed = svc.repo.claim(row["id"], "probing", auto.claim)
        self.assertEqual(claimed["attempt"], 1)
        svc.cancel_auto_job(cancelled["jobId"])
        self.stop_instance(svc)
        svc = self.start()
        self.assertEqual(svc.get_auto_job(cancelled["jobId"])["state"], "cancelled")
        self.assertEqual(svc.repo.job(row["id"])["state"], "queued")
        self.asset(active)
        self.assertEqual(svc.repo.job(row["id"])["attempt"], 2)

    def test_restart_commits_verified_publish_intent(self):
        svc = self.start()
        order = self.order()
        run = svc.repo.one("SELECT * FROM auto_runs WHERE id=?", (self.run_id(order),))
        probe, = svc.automation._run_jobs(run)
        first = svc.repo.claim(probe["id"], "probing", svc.automation.claim)
        payload = svc.payload(first)
        _, reply = self.worker.run(first["id"], first["attempt"], payload, None, None, None)
        svc.automation.preview_done(first, payload, [], reply["result"])
        child = svc.automation._run_jobs(run)[0]
        row = svc.repo.claim(child["id"], "downloading", svc.automation.claim)
        _, reply = self.worker.run(row["id"], row["attempt"], svc.payload(row), None, None, None)
        svc.repo.change(row["id"], row["attempt"], state="publishing")
        result = reply["result"]
        with svc.repo.write() as db:
            asset = svc.automation.files.prepare_asset(
                db, run, row, result["path"], "content", "object.bin", self.now + 3600, result)
            db.execute("UPDATE auto_runs SET result_json=? WHERE id=?",
                       (dump({"requestedPresetId": None, "effectivePresetId": None, "deliveryNote": None}), run["id"]))
        svc.automation.files.move(asset)
        self.stop_instance(svc)
        svc = self.start()
        current = svc.get_auto_job(order["jobId"])
        self.assertEqual(current["state"], "completed")
        self.assertEqual(current["result"]["assets"][0]["assetId"], asset["id"])
        self.assertEqual(digest(current["result"]["assets"][0]["localPath"]), result["sha256"])
        self.assertEqual(svc.repo.job(row["id"])["attempt"], 1)

    def test_guard_revision_three_rate_buckets_and_capacity(self):
        svc = self.start()
        guard = svc.get_auto_settings()
        self.assertEqual((guard["maxSizeMb"], guard["maxDurationSeconds"], guard["reuseSeconds"]), (50, 600, 600))
        with self.assertRaises(MediaError):
            svc.update_auto_settings({"maxSizeMb": True}, 0)
        svc.update_auto_settings({"requestsPerMinute": 3, "keyPerMinute": 2, "callerPerMinute": 1}, 0)
        with self.assertRaises(Conflict):
            svc.update_auto_settings({"accepting": False}, 0)
        with svc.repo.write() as db:
            db.execute("INSERT INTO auto_keys(id,name,kind,created_at) VALUES ('bot','bot','bot',?)", (self.now,))
        first = svc.deliver({"url": URL, "callerId": "a"}, idempotency_key=(token := str(uuid4())))
        self.assertEqual(svc.deliver({"url": URL, "callerId": "a"}, idempotency_key=token)["jobId"], first["jobId"])
        with self.assertRaises(MediaError) as e:
            svc.deliver({"url": URL, "callerId": "a"})
        self.assertEqual(e.exception.code, "RATE_LIMIT")
        svc.deliver({"url": URL, "callerId": "b"})
        with self.assertRaises(MediaError):
            svc.deliver({"url": URL, "callerId": "c"})
        svc.deliver({"url": URL}, key_id="bot")
        with self.assertRaises(MediaError):
            svc.deliver({"url": URL, "callerId": "b"}, key_id="bot")
        self.now += 60
        svc.update_auto_settings({"tempQuotaMb": 100}, 1)
        self.assertEqual(Settings(self.root / "settings.json").automation()["settingsRevision"], 2)
        over = self.order()
        failed = self.dispatch_until(over, "failed")
        self.assertEqual(failed["error"]["code"], "TEMP_FULL")
        svc.update_auto_settings({"accepting": False}, 2)
        with self.assertRaises(MediaError) as e:
            self.order()
        self.assertEqual(e.exception.code, "INTAKE_PAUSED")

