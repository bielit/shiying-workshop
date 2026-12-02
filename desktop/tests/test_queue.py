import json
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from desktop.app.config import Settings
from desktop.app.controller import Controller
from desktop.app.daemon import ControlServer
from desktop.app.engine_client import EngineClient
from desktop.app.platform_runtime import Discovery
from desktop.app.publish import publish
from desktop.app.repository import ACTIVE, READY, Conflict, Repository
from desktop.app.scheduler import Scheduler
from desktop.app.service import EngineService
from shared.engine.contracts import PRESETS
from shared.engine.download import Control
from shared.engine.errors import MediaError, describe
from shared.engine.worker import perform


class HoldingWorker:
    def __init__(self):
        self.release = threading.Event()

    def run(self, job, attempt, payload, on_event, command, force):
        while not self.release.wait(.02):
            if command() or force.is_set():
                return "done", {"state": "cancelled" if command() == "cancel" else "paused"}
        return "error", {"code": "NETWORK"}


class QueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "queue.sqlite3"
        self.repo = Repository(self.path)
        self.addCleanup(self.repo.close)

    def source(self, kind="url"):
        return self.repo.submit([(kind, "样本", "https://example.com/video")], {})["sourceIds"][0]

    def controller(self):
        from PySide6.QtWidgets import QApplication

        self.app = QApplication.instance() or QApplication([])
        root = self.path.parent
        service = EngineService(root, settings=Settings(self.path.with_suffix(".json")), repo=self.repo,
                                secrets=(SimpleNamespace(read=lambda _: ""), lambda value, **_: value),
                                host=HoldingWorker(), autostart=False)
        self.addCleanup(service.close)
        server = ControlServer(service)
        self.addCleanup(server.server_close)
        discovery = Discovery(root)
        discovery.publish(server.identity)
        self.addCleanup(discovery.remove, service.instance_id)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        controller = Controller(EngineClient(root))
        self.addCleanup(controller.close)
        controller.payload = service.payload
        return controller

    def test_all_six_presets_accept_empty_advanced(self):
        controller = self.controller()
        title = '片段 #话题\n🟢 "引号"?'
        for kind in ("local", "url"):
            source = self.source(kind)
            item = {"id": "clip", "title": title}
            for preset in PRESETS:
                with self.subTest(kind=kind, preset=preset):
                    tracks = (None, 2) if kind == "local" else ("v60", "aac")
                    controller.add_outputs([(source, kind, item, *tracks, False)], preset, {})
            rows = [r for r in self.repo.snapshot() if r["source"] == source and r["media"] == "clip"]
            self.assertCountEqual([r["options"]["presetId"] for r in rows], PRESETS.keys())
            for row in rows:
                self.assertEqual(controller.payload(row)["advanced"], {})
                self.assertEqual(row["options"]["title"], title)

    def test_recent_history_limit_persistence_and_fresh_download_payload(self):
        controller = self.controller()
        item = {"id": "clip", "title": "样本", "selected": True, "durationMs": 3000, "label": "动图",
                "defaultVideo": "v60", "defaultAudio": "aac", "covers": [{"url": "https://cdn.invalid/signed"}],
                "qualities": [{"id": "v60", "height": 1080, "url": "https://cdn.invalid/signed"}],
                "audioTracks": [{"id": "aac"}], "localCover": "already-removed.jpg"}
        sources = []
        for index in range(22):
            url = f"https://x.com/i/web/status/{index + 100}"
            source = self.repo.submit([("url", "推特链接", url)], {})["sourceIds"][0]
            row = next(r for r in self.repo.snapshot() if r["source"] == source)
            self.repo.metadata(row, [item])
            sources.append(source)
        other = Repository(self.path)
        self.addCleanup(other.close)
        self.assertEqual([r["source"] for r in other.recent_parses()], sources[2:][::-1])
        self.assertIsNone(other.parsed_source(sources[1]))
        self.assertEqual(len(other.snapshot()), 22)

        opened = []
        controller.preview.connect(lambda *args: opened.append(args))
        self.assertTrue(controller.reopen_parse(sources[-1]))
        self.assertFalse(controller.reopen_parse(sources[0]))
        source, kind, origin, rows = opened[0]
        self.assertEqual((kind, origin), ("url", "推特链接"))
        self.assertNotIn("cdn.invalid", str(rows))
        self.assertEqual(rows[0]["localCover"], "already-removed.jpg")
        controller.add_outputs([(source, kind, rows[0], "v60", "aac", False)], "mp4_hd", {})
        job = next(r for r in self.repo.snapshot() if r["operation"] == "download_and_convert")
        payload = controller.payload(job)
        self.assertEqual(payload["url"], "https://x.com/i/web/status/121")
        self.assertEqual((payload["mediaId"], payload["videoId"], payload["audioId"]), ("clip", "v60", "aac"))
        self.assertNotIn("cdn.invalid", str(payload))

        original_url = payload["url"]
        old_track = {"url": "https://cdn.invalid/expired"}
        new_track = {"url": "https://cdn.invalid/refreshed"}
        audio_track = {"url": "https://cdn.invalid/audio"}
        metadata = [{"id": "clip", "defaultVideo": "other", "defaultAudio": "aac"}]
        extractor = Mock(side_effect=[
            (metadata, {"clip": {"v60": old_track, "aac": audio_track}}),
            (metadata, {"clip": {"v60": new_track, "aac": audio_track}}),
        ])
        downloader = Mock()
        downloader.track.side_effect = [
            HTTPError(old_track["url"], 403, "expired", {}, None),
            {"path": "video.mp4"}, {"path": "audio.m4a"},
        ]
        channel = Mock()
        with patch("shared.engine.worker.extract", extractor), patch(
            "shared.engine.worker.Downloader", return_value=downloader
        ), patch("shared.engine.worker.probe"), patch("shared.engine.worker.build"), patch(
            "shared.engine.worker.execute", return_value={"sizeBytes": 1}
        ):
            perform(payload | {"workDir": str(self.path.parent)}, job["id"], 1, channel, Control())
        self.assertEqual([args[0] for args, _ in extractor.call_args_list], [original_url, original_url])
        self.assertEqual([args[0] for args, _ in downloader.track.call_args_list], [old_track, new_track, audio_track])
        channel.emit.assert_called_with("done", job["id"], 1, {"state": "completed", "result": {"sizeBytes": 1}})
        controller.remove_parse(source)
        self.assertEqual(len(other.recent_parses()), 19)
        controller.remove_parse()
        self.assertEqual(other.recent_parses(), [])
        self.assertEqual(len(other.snapshot()), 23)

    def test_limits(self):
        host = HoldingWorker()
        scheduler = Scheduler(self.repo, lambda row: {"operation": row["operation"]}, host=host, autostart=False)
        self.addCleanup(scheduler.shutdown, 1)
        for _ in range(4):
            source = self.source()
            self.repo.enqueue(source, "clip", "download_and_convert", {})
            self.repo.enqueue(source, "clip", "convert_local", {})
        scheduler.dispatch()
        self.assertCountEqual(scheduler.running.values(), ["parse", "parse", "download", "download", "convert"])
        scheduler.dispatch()
        self.assertEqual(len(scheduler.running), 5)

    def test_restart_pause_and_resume_increments_attempt(self):
        self.source()
        job = self.repo.snapshot()[0]["id"]
        first = self.repo.claim(job, "probing")
        self.repo.checkpoint(job, first["attempt"], {"stage": "download"})
        other = Repository(self.path)
        self.addCleanup(other.close)
        other.recover()
        self.assertEqual(other.job(job)["state"], "paused")
        self.assertEqual(other.job(job)["details"]["pauseReason"], "上次中断")
        self.assertEqual(other.action(job, "resume"), "queued")
        second = other.claim(job, "probing")
        self.assertEqual(second["attempt"], first["attempt"] + 1)
        self.assertFalse(other.change(job, first["attempt"], state="completed"))

    def test_cancel_and_network_retry(self):
        source = self.source()
        job = self.repo.enqueue(source, "clip", "download_and_convert", {})
        with self.assertRaises(Conflict):
            self.repo.action(job, "resume")
        self.assertEqual(self.repo.action(job, "cancel"), "cancelled")
        self.assertEqual(self.repo.action(job, "retry"), "queued")
        row = self.repo.claim(job, "downloading")
        scheduler = Scheduler(self.repo, lambda _: {}, autostart=False)
        self.addCleanup(scheduler.shutdown)
        with patch("desktop.app.scheduler.time.time", return_value=100):
            scheduler._fail(row, {"code": "NETWORK"})
        record = self.repo.job(job)
        self.assertEqual((record["state"], record["retries"], record["next_at"]), ("retry_wait", 1, 102))
        self.assertEqual(self.repo.action(job, "retry"), "queued")
        self.assertEqual(self.repo.job(job)["retries"], 0)

    def test_failure_diagnostics_persist_locally(self):
        source = self.source()
        preview = self.repo.snapshot()[0]["id"]
        output = self.repo.enqueue(source, "clip", "download_and_convert", {})
        notices = []
        scheduler = Scheduler(self.repo, lambda _: {}, lambda kind, value: notices.append((kind, value)),
                              autostart=False)
        self.addCleanup(scheduler.shutdown)
        error = describe(MediaError("X_LOGIN_HINT"), "extract", {"host": "x.com", "proxyMode": "direct"})
        for job, state in ((preview, "probing"), (output, "downloading")):
            scheduler._fail(self.repo.claim(job, state), error)
            stored = self.repo.job(job)
            self.assertEqual(stored["details"]["debug"], error["debug"])
            self.assertNotIn("debug", self.repo.public(stored))
        self.assertEqual(notices, [("preview_error", (error["message"], error["debug"]))])
        self.assertEqual(self.repo.latest_preview_error()["debug"], error["debug"])
        self.repo.action(output, "retry")
        self.assertIsNone(self.repo.job(output)["details"]["debug"])

    def saved_file(self, source, title, destination=None):
        job = self.repo.enqueue(source, title, "download_file", {})
        row = self.repo.claim(job, "downloading")
        payload = b"saved asset " + title.encode("utf-8")
        temp = self.path.parent / "download.part"
        temp.write_bytes(payload)
        asset = publish(self.repo, job, row["attempt"], temp, destination or self.path.parent / "saved",
                        title + ".txt", None, file_mime="text/plain")
        return job, asset, payload

    def test_delete_job_and_clear_finished_preserve_assets_and_files(self):
        source = self.source("file")
        preview = self.repo.snapshot()[0]["id"]
        self.repo.change(preview, 0, state="completed")
        single, first, first_bytes = self.saved_file(source, "single")
        bulk, second, second_bytes = self.saved_file(source, "bulk")
        cancelled = self.repo.enqueue(source, "cancel", "download_file", {})
        self.repo.action(cancelled, "cancel")
        failed = self.repo.enqueue(source, "fail", "download_file", {})
        self.repo.change(failed, 0, state="failed")
        keep = []
        for state in ACTIVE + READY + ("paused", "running"):
            job = self.repo.enqueue(source, state, "download_file", {})
            self.repo.change(job, 0, state=state)
            self.repo.checkpoint(job, 0, {"stage": state})
            keep.append(job)
        before = self.repo.assets("file")

        self.assertTrue(self.repo.delete_job(single))
        self.assertFalse(self.repo.delete_job(single))
        self.assertEqual(self.repo.assets("file"), before)
        self.assertEqual(Path(first["path"]).read_bytes(), first_bytes)
        self.assertCountEqual(self.repo.clear_finished_jobs(), [preview, bulk, cancelled, failed])
        self.assertFalse(self.repo.clear_finished_jobs())
        self.assertCountEqual([r["id"] for r in self.repo.snapshot()], keep)
        self.assertCountEqual([r["job"] for r in self.repo.rows("SELECT job FROM checkpoints")], keep)
        self.assertEqual({r["job"] for r in self.repo.rows("SELECT job FROM events")}, set(keep))
        self.assertEqual(self.repo.assets("file"), before)
        for asset, expected in ((first, first_bytes), (second, second_bytes)):
            self.assertEqual(Path(asset["path"]).read_bytes(), expected)
            self.assertEqual(self.repo.asset_link(asset["id"]), "https://example.com/video")
        self.assertEqual(self.repo.rows("PRAGMA foreign_key_check"), [])

    def test_scheduler_deletes_after_worker_stops_and_preserves_finished_file_inside_work(self):
        started = threading.Event()
        cancelled = threading.Event()
        stopped = threading.Event()
        changed = threading.Event()
        worker = Mock()

        def run(job, attempt, payload, on_event, command, force):
            started.set()
            while not command() and not force.wait(.01):
                pass
            if command() == "cancel":
                cancelled.set()
            stopped.wait(2)
            return "done", {"state": "cancelled"}

        worker.run.side_effect = run
        scheduler = Scheduler(self.repo, lambda _: {}, lambda *_: changed.set(), host=worker,
                              data=self.path.parent, autostart=False)
        self.addCleanup(scheduler.shutdown, 1)
        source = self.source("file")
        job = self.repo.snapshot()[0]["id"]
        temporary = self.path.parent / "work" / job / "unfinished.part"
        temporary.parent.mkdir(parents=True)
        temporary.write_bytes(b"incomplete")
        scheduler.dispatch()
        self.assertTrue(started.wait(2))
        scheduler.delete_job(job)
        self.assertTrue(cancelled.wait(2))
        self.assertEqual(self.repo.job(job)["state"], "cancelling")
        self.assertTrue(temporary.is_file())
        changed.clear()
        stopped.set()
        self.assertTrue(changed.wait(2))
        self.assertIsNone(self.repo.job(job))
        self.assertFalse(temporary.parent.exists())

        destination_holder = self.repo.enqueue(source, "destination holder", "download_file", {})
        saved, asset, expected = self.saved_file(source, "do not remove", temporary.parent.parent / destination_holder)
        self.repo.action(destination_holder, "cancel")
        scheduler.clear_finished_jobs()
        self.assertIsNone(self.repo.job(saved))
        self.assertIsNone(self.repo.job(destination_holder))
        self.assertEqual(Path(asset["path"]).read_bytes(), expected)

    def test_version_two_migration_retains_saved_files_after_queue_deletion(self):
        job, asset, content = self.saved_file(self.source("file"), "legacy")
        with self.repo.write() as db:
            db.execute("ALTER TABLE assets RENAME TO previous_assets")
            db.execute("""CREATE TABLE assets (
                id TEXT PRIMARY KEY, job TEXT NOT NULL REFERENCES jobs(id),
                kind TEXT NOT NULL, path TEXT NOT NULL, name TEXT NOT NULL, mime TEXT NOT NULL,
                size INTEGER NOT NULL, duration INTEGER, sha256 TEXT NOT NULL, created TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'published', category TEXT NOT NULL DEFAULT 'media', UNIQUE(job, kind))""")
            db.execute("""INSERT INTO assets SELECT id,job,kind,path,name,mime,size,duration,sha256,created,
                status,category FROM previous_assets""")
            db.execute("DROP TABLE previous_assets")
            for table in ("auto_assets", "auto_requests", "auto_runs", "auto_keys",
                          "auto_security", "auto_login_limits", "auto_counts"):
                db.execute("DROP TABLE " + table)
            db.execute("PRAGMA user_version=2")
        migrated = Repository(self.path)
        self.addCleanup(migrated.close)
        self.assertTrue(migrated.delete_job(job))
        self.assertEqual(migrated.assets("file")[0]["id"], asset["id"])
        self.assertEqual(migrated.asset_link(asset["id"]), "https://example.com/video")
        self.assertEqual(Path(asset["path"]).read_bytes(), content)
        self.assertEqual(migrated.rows("PRAGMA foreign_key_check"), [])

    def test_open_settings_persist_and_upgrade_old_config(self):
        path = self.path.with_suffix(".json")
        path.write_text(json.dumps({"themeMode": "dark"}), encoding="utf-8")
        settings = Settings(path)
        blank = {"video": "", "audio": "", "file": ""}
        self.assertEqual(settings.get("openMode"), "system")
        self.assertEqual(settings.get("openApps"), blank)
        apps = {key: str(self.path.parent / (key + " player.exe")) for key in blank}
        for mode in ("ask", "custom", "system"):
            settings.update(openMode=mode, openApps=apps)
            restored = Settings(path)
            self.assertEqual(restored.get("openMode"), mode)
            self.assertEqual(restored.get("openApps"), apps)
            self.assertEqual(restored.get("themeMode"), "dark")
        settings.update(openMode="legacy", openApps={"audio": apps["audio"]})
        self.assertEqual(Settings(path).get("openMode"), "system")
        self.assertEqual(Settings(path).get("openApps"), blank | {"audio": apps["audio"]})
