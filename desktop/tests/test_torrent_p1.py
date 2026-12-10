"""P1 tests using isolated data directories, real SQLite and the pinned Windows wheel."""
import ctypes
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Barrier, Event, Thread
from unittest.mock import patch
from uuid import uuid4

from desktop.app import torrent_runtime
from desktop.app.config import TORRENT_DEFAULTS, Settings, prepare_data
from desktop.app.platform_win.job_object import api, kernel
from desktop.app.repository import Conflict, Repository
from desktop.app.service import EngineService
from desktop.app.torrent_manager import QUOTAS, TorrentManager, TorrentWorkerError
from desktop.app.torrent_tools import TorrentTools
from shared.engine.errors import MediaError
from shared.engine.probe import NO_WINDOW
from shared.engine.runtime_paths import SOURCE_ROOT

WHEEL = SOURCE_ROOT / "desktop" / ".local" / "cache" / torrent_runtime.WHEEL_FILENAME
URL = "https://example.com/p1-fixture.mp4"


def task(repo, *, state="metadata", share="none", v1=None, v2=None):
    task_id = str(uuid4())
    with repo.write() as db:
        db.execute("""INSERT INTO torrent_tasks
            (id,origin,source_kind,source_ref,infohash_v1,infohash_v2,content_state,share_state,created_at,updated_at)
            VALUES (?,'desktop','magnet',?,?,?,?,?,1,1)""",
                   (task_id, b"opaque fixture", v1, v2, state, share))
    return task_id


class TorrentP1Tests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="拾影磁力 P1 ", ignore_cleanup_errors=True)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.path = self.root / "queue.sqlite3"

    def v4(self):
        with patch.object(Repository, "_migrate_torrent"):
            return Repository(self.path)

    def repo(self):
        repo = Repository(self.path)
        self.addCleanup(repo.close)
        return repo

    def manager(self, repo):
        manager = TorrentManager(self.root, repo)
        self.addCleanup(manager.close)
        return manager

    def tools(self, *, bundled_wheel=None, manager=None):
        tools = TorrentTools(self.root, lambda: {"mode": "direct"}, bundled_wheel=bundled_wheel,
                             lifecycle_lock=manager.lifecycle_lock if manager else None)
        self.addCleanup(tools.close)
        return tools

    def install_done(self, tools, expected="installed"):
        tools.thread.join(timeout=40)
        status = tools.status()
        self.assertFalse(status["installing"], status)
        self.assertEqual(status["stage"], expected, status)
        return status

    def require_wheel(self):
        if os.name != "nt":
            self.skipTest("The pinned native wheel targets Windows")
        self.assertTrue(WHEEL.is_file(), f"Missing P1 acceptance fixture: {WHEEL}")

    def test_v4_upgrade_preserves_wal_data_and_creates_one_verified_backup(self):
        old = self.v4()
        self.addCleanup(old.close)
        self.assertEqual(old.one("PRAGMA user_version")["user_version"], 4)
        old.submit([("file", "fixture", URL)], {})
        with old.write() as db:
            db.execute("INSERT INTO devices(id,name,token_key,digest,expires) VALUES (?,?,?,?,?)",
                       ("phone", "old phone", "token key", b"digest", "2099"))
        before = old.snapshot()
        legacy_schema = old.rows("SELECT name,sql FROM sqlite_master ORDER BY name")
        barrier = Barrier(2)

        def open_v5():
            barrier.wait(timeout=3)
            opened = Repository(self.path)
            try:
                return opened.one("PRAGMA user_version")["user_version"], opened.snapshot()
            finally:
                opened.close()

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: open_v5(), range(2)))
        self.assertEqual(results, [(5, before)] * 2)
        current = self.repo()
        self.assertEqual(current.rows("PRAGMA foreign_key_check"), [])
        upgraded_schema = {row["name"]: row["sql"] for row in current.rows("SELECT name,sql FROM sqlite_master")}
        self.assertTrue(all(upgraded_schema[row["name"]] == row["sql"] for row in legacy_schema))
        backup, = self.root.glob("queue.sqlite3.v4-*.backup")
        with closing(sqlite3.connect(backup)) as original:
            self.assertEqual(original.execute("PRAGMA user_version").fetchone(), (4,))
            self.assertEqual(original.execute("PRAGMA journal_mode").fetchone(), ("delete",))
            self.assertEqual(original.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(original.execute("SELECT name FROM devices").fetchone(), ("old phone",))
            self.assertEqual(original.execute("SELECT id FROM jobs").fetchone(), (before[0]["id"],))
            self.assertIsNone(original.execute("SELECT 1 FROM sqlite_master WHERE name='torrent_tasks'").fetchone())
        self.assertEqual(list(self.root.glob("queue.sqlite3.v4-*.backup")), [backup])

    def test_v4_rollback_keeps_valid_backup_and_old_tables(self):
        old = self.v4()
        old.close()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO batches VALUES ('broken','missing',NULL,NULL,'{}','2000')")
        with self.assertRaises(sqlite3.IntegrityError):
            Repository(self.path)
        backup, = self.root.glob("queue.sqlite3.v4-*.backup")
        for path in (self.path, backup):
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (4,))
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                self.assertEqual(db.execute("SELECT device FROM batches").fetchone(), ("missing",))
                self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'torrent_%'").fetchall(), [])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA user_version=6")
        with self.assertRaises(ValueError):
            Repository(self.path)

    def test_hash_deduplication_and_independent_published_collection(self):
        repo = self.repo()
        first = task(repo, v1="a" * 40, v2="b" * 64, state="published")
        for v1, v2 in (("a" * 40, None), (None, "b" * 64)):
            with self.assertRaises(sqlite3.IntegrityError):
                task(repo, v1=v1, v2=v2)
            task(repo, state="failed", v1=v1, v2=v2)
            task(repo, state="cancelled", v1=v1, v2=v2)
        collection, asset = str(uuid4()), str(uuid4())
        with repo.write() as db:
            db.execute("INSERT INTO torrent_files VALUES (?,0,'a','a',1,1)", (first,))
            db.execute("INSERT INTO torrent_publish_intents VALUES (?,?,'{}',1)", (first, collection))
            db.execute("""INSERT INTO torrent_collections VALUES (?,?,'folder','C:/published',1,1,'published',1)""",
                       (collection, first))
            db.execute("""INSERT INTO torrent_asset_files VALUES
                        (?,?,0,'a','C:/published/a',1,'digest','application/octet-stream','published')""",
                       (asset, collection))
            db.execute("DELETE FROM torrent_tasks WHERE id=?", (first,))
        self.assertEqual(repo.rows("SELECT * FROM torrent_files"), [])
        self.assertEqual(repo.rows("SELECT * FROM torrent_publish_intents"), [])
        self.assertEqual(repo.one("SELECT task_id FROM torrent_collections")["task_id"], first)
        self.assertEqual(repo.one("SELECT collection_id FROM torrent_asset_files")["collection_id"], collection)
        task(repo, v1="a" * 40, v2="b" * 64)

    def test_resume_atomic_generations_integrity_recovery_and_queue_counts(self):
        repo = self.repo()
        manager = self.manager(repo)
        captured = task(repo)
        task(repo, state="downloading")
        task(repo, state="publishing")
        task(repo, state="published", share="seeding")
        task(repo, state="awaiting_selection")
        self.assertEqual(QUOTAS, {"metadata": 2, "download": 2, "publish": 1, "seed": 4})
        self.assertEqual(manager.active_counts(), dict.fromkeys(("metadata", "downloading", "publishing", "seeding"), 1))
        self.assertTrue(manager.busy())
        first = manager.save_resume(captured, 1, b"first")
        second = manager.save_resume(captured, 2, b"second")
        with patch("desktop.app.torrent_manager.os.replace", side_effect=OSError("simulated replace failure")):
            with self.assertRaises(OSError):
                manager.save_resume(captured, 3, b"interrupted")
        self.assertEqual(repo.one("SELECT resume_gen FROM torrent_tasks WHERE id=?", (captured,))["resume_gen"], 2)
        self.assertEqual(set(first.parent.iterdir()), {first, second})
        third = manager.save_resume(captured, 3, b"third")
        self.assertEqual(set(first.parent.iterdir()), {second, third})
        self.assertEqual(manager.read_resume(captured, 3), b"third")
        with self.assertRaises(Conflict):
            manager.save_resume(captured, 5, b"out of order")
        with self.assertRaises(ValueError):
            manager.read_resume("../escape", 3)
        third.write_bytes(second.read_bytes())
        with self.assertRaisesRegex(ValueError, "generation or SHA-256"):
            manager.read_resume(captured, 3)
        good = second.read_bytes()
        second.write_bytes(good[:-1] + b"x")
        with self.assertRaisesRegex(ValueError, "generation or SHA-256"):
            manager.read_resume(captured, 2)
        second.write_bytes(good)
        entered, release = Event(), Event()
        real_read = manager.read_resume

        def delayed_read(*args):
            entered.set()
            release.wait(3)
            return real_read(*args)

        with patch.object(manager, "read_resume", side_effect=delayed_read):
            recovery = manager.recover()
            try:
                self.assertTrue(entered.wait(3))
                self.assertTrue(recovery.is_alive())
                self.assertIsNone(manager._proc)
            finally:
                release.set()
                recovery.join(5)
        self.assertFalse(recovery.is_alive())
        self.assertEqual(manager.recovered[captured], 2)

    def test_legacy_settings_guards_service_commands_and_close_order(self):
        prepare_data(self.root)
        settings_path = self.root / "settings.json"
        settings_path.write_text(json.dumps({"downloadThreads": 3, "torrentPort": 12,
                                            "torrentUseProxy": "yes", "torrentTrackers": ["file:///bad"]}),
                                 encoding="utf-8")
        engine = EngineService(self.root, autostart=False)
        self.addCleanup(engine.close)
        self.assertIs(engine.torrent_tools.lifecycle_lock, engine.torrents.lifecycle_lock)
        snapshot = engine.sync()["snapshot"]
        self.assertEqual(snapshot["settings"]["downloadThreads"], 3)
        self.assertEqual({key: snapshot["settings"][key] for key in TORRENT_DEFAULTS}, TORRENT_DEFAULTS)
        self.assertIs(snapshot["settings"]["torrentUseProxy"], False)
        self.assertEqual(snapshot["settings"]["proxyMode"], "system")
        self.assertFalse(snapshot["torrentTools"]["ready"])
        self.assertEqual(snapshot["torrentSummary"], engine.torrents.active_counts())
        self.assertEqual(engine.execute("torrent_tools_status", []), snapshot["torrentTools"])
        engine.execute("torrent_tools_cancel", [])
        self.assertFalse(engine.get_auto_settings()["allowMagnetIntake"])
        with self.assertRaises(MediaError):
            engine.update_auto_settings({"allowMagnetIntake": 1}, 0)
        self.assertTrue(engine.update_auto_settings({"allowMagnetIntake": True}, 0)["allowMagnetIntake"])
        updates = {"torrentSeedMode": "forever", "torrentShareRatio": 0.1, "torrentSeedMinutes": 43200,
                   "torrentUploadLimitKbps": 0, "torrentDownloadLimitKbps": 1000000, "torrentPort": 65535,
                   "torrentUseProxy": True, "torrentTrackers": ["udp://tracker.example:80/announce"],
                   "torrentTrackersUpdatedAt": 10.5}
        engine.update_settings(updates)
        reloaded = Settings(settings_path)
        self.assertEqual({key: reloaded.get(key) for key in updates}, updates)
        for key, bad in (("torrentSeedMode", []), ("torrentShareRatio", float("nan")),
                         ("torrentSeedMinutes", True), ("torrentUploadLimitKbps", -1),
                         ("torrentDownloadLimitKbps", 1000001), ("torrentPort", 1023),
                         ("torrentUseProxy", 1), ("torrentTrackers", ["https://user@tracker.example/announce"]),
                         ("torrentTrackersUpdatedAt", float("inf"))):
            with self.subTest(key=key), self.assertRaises(ValueError):
                engine.update_settings({key: bad})
        task(engine.repo, state="queued")
        with self.assertRaises(Conflict):
            engine.begin_stop(idle_only=True)
        with self.assertRaises(Conflict):
            engine.execute("torrent_tools_uninstall", [])

        order = []
        close_tools, close_worker, close_repo = engine.torrent_tools.close, engine.torrents.close, engine.repo.close

        def track(name, close):
            order.append(name)
            close()

        with (patch.object(engine.torrent_tools, "close", side_effect=lambda: track("tools", close_tools)),
              patch.object(engine.torrents, "close", side_effect=lambda: track("worker", close_worker)),
              patch.object(engine.repo, "close", side_effect=lambda: track("repo", close_repo))):
            engine.close()
        self.assertEqual(order, ["tools", "worker", "repo"])
        engine.owns_repo = False

    def test_bundled_install_uses_no_transport_and_manual_import_rejects_bad_files(self):
        self.require_wheel()
        prepare_data(self.root)
        with patch("desktop.app.torrent_tools.bundled", return_value=WHEEL) as bundled:
            engine = EngineService(self.root, autostart=False)
        self.addCleanup(engine.close)
        bundled.assert_called_once_with("extensions/torrent/" + WHEEL.name)
        tools = engine.torrent_tools
        self.assertTrue(tools.status()["bundledAvailable"])
        with patch("desktop.app.torrent_tools.Transport") as transport:
            self.assertTrue(engine.execute("torrent_tools_install", [])["installing"])
            self.assertTrue(self.install_done(tools)["ready"])
            transport.assert_not_called()
        bad = self.root / "bad.whl"
        for data, message in ((b"small", "size"), (b"x" * torrent_runtime.WHEEL_SIZE, "SHA-256")):
            bad.write_bytes(data)
            engine.execute("torrent_tools_import", [str(bad)])
            status = self.install_done(tools, "failed")
            self.assertTrue(status["ready"])
            self.assertIn(message, status["error"])
        engine.execute("torrent_tools_uninstall", [])
        self.assertFalse((self.root / "extensions" / "torrent").exists())

    def test_manual_import_worker_pipe_uninstall_and_windows_job(self):
        self.require_wheel()
        prepare_data(self.root)
        engine = EngineService(self.root, autostart=False)
        self.addCleanup(engine.close)
        tools, manager = engine.torrent_tools, engine.torrents
        self.assertTrue(engine.execute("torrent_tools_import", [str(WHEEL)])["installing"])
        self.assertEqual(self.install_done(tools)["source"], "import")
        ready = manager.ensure_worker()
        process = manager._proc
        in_job = wintypes.BOOL()
        inside_job = api(kernel(), "IsProcessInJob", wintypes.BOOL, wintypes.HANDLE, wintypes.HANDLE,
                         ctypes.POINTER(wintypes.BOOL))
        self.assertTrue(inside_job(int(process._handle), manager._job.handle, ctypes.byref(in_job)))
        self.assertTrue(in_job.value)
        self.assertEqual(manager.call("ready", {}), ready)
        self.assertEqual(manager.call("ping", {}), {})
        initial = manager.call("status", {})
        self.assertFalse(initial["listening"])
        self.assertFalse(initial["dhtEnabled"])
        self.assertFalse(initial["configured"])
        configured = manager.call("configure", {"uploadLimitKbps": 345, "downloadLimitKbps": 678})
        self.assertTrue(configured["configured"])
        self.assertEqual((configured["uploadLimitKbps"], configured["downloadLimitKbps"]), (345, 678))
        self.assertFalse(configured["listening"])
        self.assertFalse(configured["dhtEnabled"])
        online = manager.call("configure", {"networkEnabled": True, "port": 0, "enableDht": False})
        self.assertTrue(online["listening"], online)
        self.assertGreater(online["listenPort"], 0)
        proxied = manager.call("configure", {"proxy": "socks5://user:pass@127.0.0.1:1"})
        self.assertTrue(proxied["proxyConfigured"])
        self.assertNotIn("pass", json.dumps(proxied))
        for command, payload, code in (("configure", {"port": True}, "INVALID_CONFIG"),
                                       ("configure", {"proxy": "file:///bad"}, "INVALID_CONFIG"),
                                       ("status_unknown", {}, "UNKNOWN_COMMAND"),
                                       ("save_resume", {}, "NOT_IMPLEMENTED")):
            with self.subTest(command=command), self.assertRaises(TorrentWorkerError) as error:
                manager.call(command, payload)
            self.assertEqual(error.exception.code, code)
        offline = manager.call("configure", {"networkEnabled": False, "proxy": None})
        self.assertFalse(offline["listening"])
        self.assertFalse(offline["proxyConfigured"])
        self.assertEqual(manager.ensure_worker(), ready)
        self.assertEqual(manager.call("shutdown", {}), {})
        self.assertEqual(process.wait(timeout=2), 0)
        self.assertIsNone(manager._proc)
        manager.ensure_worker()
        process = manager._proc
        ffmpeg = self.root / "extensions" / "ffmpeg"
        ffmpeg.mkdir()
        (ffmpeg / "sentinel").write_bytes(b"keep")
        other = self.root / "extensions" / "torrent" / "other-version"
        other.mkdir()
        library = self.root / "downloads" / "completed"
        library.write_bytes(b"keep")
        engine.execute("torrent_tools_uninstall", [])
        self.assertEqual(process.wait(timeout=2), 0)
        self.assertFalse((other.parent / torrent_runtime.VERSION).exists())
        self.assertTrue(other.is_dir())
        self.assertEqual((ffmpeg / "sentinel").read_bytes(), b"keep")
        self.assertEqual(library.read_bytes(), b"keep")

    def test_windows_worker_is_reaped_on_abrupt_supervisor_exit(self):
        self.require_wheel()
        torrent_runtime.extract_wheel(WHEEL, self.root / "extensions" / "torrent" / torrent_runtime.VERSION)
        code = """
import os, sys
from pathlib import Path
from desktop.app.repository import Repository
from desktop.app.torrent_manager import TorrentManager
root = Path(sys.argv[1])
repo = Repository(root / 'queue.sqlite3')
manager = TorrentManager(root, repo)
print(manager.ensure_worker()['pid'], flush=True)
sys.stdin.readline()
os._exit(71)
"""
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        with subprocess.Popen([sys.executable, "-B", "-c", code, str(self.root)], cwd=SOURCE_ROOT, env=env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              creationflags=NO_WINDOW) as parent:
            try:
                win = kernel()
                open_process = api(win, "OpenProcess", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
                wait = api(win, "WaitForSingleObject", wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD)
                close_handle = api(win, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
                line = []
                reader = Thread(target=lambda: line.append(parent.stdout.readline()), daemon=True)
                reader.start()
                reader.join(20)
                self.assertFalse(reader.is_alive(), "Supervisor did not report a worker PID")
                self.assertTrue(line[0].strip().isdigit(), line)
                handle = open_process(0x100000, False, int(line[0]))
                self.assertTrue(handle, "Worker exited before the supervisor")
                try:
                    parent.stdin.write(b"exit\n")
                    parent.stdin.flush()
                    self.assertEqual(parent.wait(timeout=5), 71)
                    self.assertEqual(wait(handle, 5000), 0)
                finally:
                    close_handle(handle)
            finally:
                if parent.poll() is None:
                    parent.stdin.close()
                    parent.wait(timeout=20)

    def test_uninstall_rejects_junction_before_stopping_worker(self):
        if os.name != "nt":
            self.skipTest("Windows junction acceptance")
        tools = self.tools()
        installed = self.root / "extensions" / "torrent" / torrent_runtime.VERSION
        installed.mkdir(parents=True)
        protected = self.root / "published"
        protected.mkdir()
        sentinel = protected / "keep"
        sentinel.write_bytes(b"published")
        junction = installed / "junction"
        result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(protected)],
                                capture_output=True, timeout=5, creationflags=NO_WINDOW)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(junction.is_junction())
        stopped = Event()
        with self.assertRaises(PermissionError):
            tools.uninstall(busy=False, before_remove=stopped.set)
        self.assertFalse(stopped.is_set())
        self.assertTrue(junction.is_junction())
        self.assertEqual(sentinel.read_bytes(), b"published")

    def test_loopback_install_cancel_and_rollback(self):
        self.require_wheel()
        tools = self.tools(bundled_wheel=WHEEL)
        requested, release = Event(), Event()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", str(torrent_runtime.WHEEL_SIZE))
                self.end_headers()
                if self.path == "/slow":
                    self.wfile.write(b"x")
                    requested.set()
                    release.wait(10)
                    return
                with WHEEL.open("rb") as stream:
                    shutil.copyfileobj(stream, self.wfile)

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(release.set)
        base = f"http://127.0.0.1:{server.server_port}"
        with patch.dict(os.environ, {"SHIYING_TORRENT_WHEEL_URL": base + "/slow"}):
            tools.start(online=True)
            self.assertTrue(requested.wait(5))
            with self.assertRaises(Conflict):
                tools.uninstall(busy=False)
            tools.cancel()
            self.assertFalse(self.install_done(tools, "cancelled")["ready"])
        release.set()
        with patch.dict(os.environ, {"SHIYING_TORRENT_WHEEL_URL": base + "/pinned.whl"}):
            tools.start(online=True)
            self.assertEqual(self.install_done(tools)["source"], "online")
        target = self.root / "extensions" / "torrent" / torrent_runtime.VERSION
        marker = target / "previous-marker"
        marker.write_bytes(b"previous version")
        rename = Path.rename

        def fail_activation(path, destination):
            if Path(destination) == target and path.name == torrent_runtime.VERSION:
                raise OSError("simulated activation failure")
            return rename(path, destination)

        with patch.object(Path, "rename", fail_activation):
            tools.import_wheel(WHEEL)
            self.assertTrue(self.install_done(tools, "failed")["ready"])
        self.assertEqual(marker.read_bytes(), b"previous version")
        self.assertEqual(list((self.root / "extensions").glob(".torrent-staging-*")), [])
        with self.assertRaises(Conflict):
            tools.uninstall(busy=True)
        tools.uninstall(busy=False)


if __name__ == "__main__":
    unittest.main()
