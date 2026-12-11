import base64
import errno
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from uuid import uuid4

from desktop.app.publish import commit, publish
from desktop.app.repository import Repository
from desktop.app.torrent_manager import DISPATCH_TASKS_SQL, TorrentManager
from desktop.app.torrent_worker import TorrentSession


class TorrentResumeRegressionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))).resolve()
        self.repo = Repository(self.root / "queue.sqlite")
        self.addCleanup(self.repo.close)
        self.manager = TorrentManager(self.root, self.repo, autostart=False)

    def add_task(self, *, state="downloading", intent="run", seed_mode="stop", verified=False):
        task_id = str(uuid4())
        policy = json.dumps({"manifest": True, "seedMode": seed_mode, "verified": verified})
        with self.repo.write() as db:
            db.execute("""INSERT INTO torrent_tasks
                (id,origin,source_kind,source_ref,content_state,user_intent,policy_json,
                 selected_bytes,downloaded_bytes,created_at,updated_at)
                VALUES(?,'desktop','file',?, ?, ?, ?, 100, 70, 1, 1)""",
                       (task_id, b"{}", state, intent, policy))
        return task_id

    def test_pause_and_resume_preserve_selected_progress_and_saved_generation(self):
        task_id = self.add_task()
        started = time.monotonic()
        self.manager._active[task_id] = {"phase": "download", "generation": 1,
                                         "baseDownload": 70, "baseUpload": 0, "checkpoint": started}
        tick = {"taskId": task_id, "generation": 1, "wantedDone": 37, "wantedTotal": 100,
                "totalDownload": 80, "totalUpload": 0, "sessionDownload": 12, "sessionUpload": 0,
                "proxyError": False, "selectedFinished": False}
        self.assertFalse(self.manager._update_tick(tick, started))

        self.manager._proc = Mock()
        self.manager._proc.poll.return_value = None
        resume = base64.b64encode(b"synthetic checkpoint").decode("ascii")
        rpc = {"taskId": task_id, "generation": 1}
        with (patch.object(self.manager, "start"),
              patch.object(self.manager, "call", side_effect=[{}, {"resume": resume}, {}]) as worker):
            paused = self.manager.action(task_id, "pause")
            self.assertEqual(worker.call_args_list, [call("pause", rpc), call("save_resume", rpc), call("remove", rpc)])
            self.assertEqual(paused["wantedDone"], 37)
            self.assertEqual(paused["downloadedBytes"], 82)
            resumed = self.manager.action(task_id, "resume")
            self.assertEqual(resumed["wantedDone"], 37)

        self.assertEqual(self.manager._resume_data(self.manager._task(task_id)), resume)
        replacement = TorrentManager(self.root, self.repo, autostart=False)
        self.assertEqual(replacement.jobs()[0]["wantedDone"], 37)
        replacement._active[task_id] = {"phase": "download", "generation": 2,
                                        "baseDownload": 82, "baseUpload": 0, "checkpoint": started}
        for checked in (0, 12, 37, 62):
            replacement._update_tick(tick | {"generation": 2, "wantedDone": checked}, started)
            self.assertEqual(replacement.jobs()[0]["wantedDone"], max(37, checked))

    def test_v5_adds_progress_column_and_preserves_older_queue_rows(self):
        task_id = self.add_task(intent="pause")
        with self.repo.write() as db:
            db.execute("ALTER TABLE torrent_tasks DROP COLUMN wanted_done")
        another = Repository(self.root / "queue.sqlite")
        self.addCleanup(another.close)
        restarted = TorrentManager(self.root, another, autostart=False)
        self.assertEqual(restarted.jobs()[0]["wantedDone"], 70)
        self.assertIsNone(another.one("SELECT wanted_done FROM torrent_tasks WHERE id=?", (task_id,))["wanted_done"])

    def test_dispatch_query_uses_pending_index_and_excludes_archived_tasks(self):
        queued = self.add_task(state="queued")
        self.add_task(state="queued", intent="pause")
        self.add_task(state="published", verified=True)
        seeding = self.add_task(state="published", verified=True, seed_mode="forever")
        self.add_task(state="failed")
        with (patch.object(self.manager, "_dispatch_publish") as publisher,
              patch.object(self.manager, "_candidates", return_value=())):
            self.manager._dispatch()
            rows = publisher.call_args.args[0]
        self.assertEqual({row["id"] for row in rows}, {queued, seeding})
        self.assertTrue(all("source_ref" not in row for row in rows))
        plan = self.repo.rows("EXPLAIN QUERY PLAN " + DISPATCH_TASKS_SQL)
        self.assertTrue(any("torrent_dispatch_pending" in row["detail"] for row in plan))

    def test_ticks_wake_dispatcher_without_rescanning_pending_tasks(self):
        wake = Mock()
        self.manager._wake = wake

        def tick():
            self.manager._events.put(("tick", {"tasks": [{}]}, time.monotonic()))

        actions = iter((tick, self.manager._request_dispatch, self.manager._stopping.set))
        wake.wait.side_effect = lambda _timeout: next(actions)()
        with (patch.object(self.manager, "_dispatch") as dispatch,
              patch.object(self.manager, "_update_tick", return_value=False) as update):
            self.manager._loop()
        self.assertEqual(dispatch.call_count, 2)
        update.assert_called_once()
        self.assertTrue(all(29 <= args.args[0] <= 30 for args in wake.wait.call_args_list))

    def test_restore_keeps_compatible_peers_and_discards_mismatched_resume(self):
        worker = TorrentSession.__new__(TorrentSession)
        worker.lt = Mock()
        worker.config = {"enableDht": True}
        worker.loopback = False
        worker.proxy = None
        worker._path = Mock(return_value="private-payload")
        worker._native_manifest = Mock()
        worker.lt.add_torrent_params.return_value = SimpleNamespace(peers=[], dht_nodes=[], banned_peers=[])
        flag_names = ("apply_ip_filter", "disable_lsd", "disable_dht", "disable_pex", "default_dont_download",
                      "paused", "override_trackers", "override_web_seeds", "duplicate_is_error", "upload_mode")
        worker.lt.torrent_flags = SimpleNamespace(**{name: 1 << i for i, name in enumerate(flag_names)})
        hashes = SimpleNamespace(v1="fixture", v2="")
        worker.lt.torrent_info.return_value.info_hashes.return_value = hashes
        worker.lt.read_resume_data.return_value = restored = SimpleNamespace(
            info_hashes=hashes, peers=[("8.8.8.8", 6881), ("10.0.0.1", 6882), ("1.1.1.1", 0)],
            banned_peers=[("1.1.1.1", 6882)], dht_nodes=[("8.8.4.4", 6881), ("127.0.0.1", 6881)],
            have_pieces=[True, False], save_path="ignored", trackers=["ignored"], url_seeds=["ignored"])
        resume = base64.b64encode(b"fixture").decode("ascii")
        info = {"torrentBytes": b"fixture", "isPrivate": False}
        params = worker._options("task", info, None, resume)
        self.assertIs(params, restored)
        self.assertEqual(params.have_pieces, [True, False])
        self.assertEqual(params.peers, [("8.8.8.8", 6881)])
        self.assertEqual(params.banned_peers, [("1.1.1.1", 6882)])
        self.assertEqual(params.dht_nodes, [("8.8.4.4", 6881)])
        self.assertEqual(params.save_path, "private-payload")
        self.assertEqual(params.trackers, [])
        self.assertEqual(params.url_seeds, [])

        private = worker._options("task", info | {"isPrivate": True}, None, resume)
        self.assertEqual(private.dht_nodes, [])
        restored.info_hashes = SimpleNamespace(v1="mismatch", v2="")
        self.assertIsNot(worker._options("task", info, None, resume), restored)


class PublishMoveFallbackTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))).resolve()
        self.source = self.root / "source.bin"
        self.source.write_bytes(b"synthetic contents")
        self.destination = self.root / "published"
        self.repo = Mock()

    def publish(self):
        return publish(self.repo, "job", 1, self.source, self.destination, "example.bin", None,
                       file_mime="application/octet-stream", consume=True)

    def test_move_access_error_uses_verified_staging_without_overwriting(self):
        self.destination.mkdir()
        occupied = self.destination / "example.bin"
        occupied.write_bytes(b"other owner")
        for no in (errno.EACCES, errno.EPERM, errno.EBUSY, errno.EXDEV):
            with self.subTest(errno=no):
                attempts = []

                def fail_fast_move(source, target):
                    attempts.append(source)
                    if source == self.source:
                        raise OSError(no, "simulated rename failure")
                    commit(source, target)

                self.repo.reset_mock()
                with patch("desktop.app.publish.commit", side_effect=fail_fast_move):
                    result = self.publish()
                self.assertEqual(self.source.read_bytes(), b"synthetic contents")
                self.assertEqual(Path(result["path"]).read_bytes(), b"synthetic contents")
                self.assertEqual(occupied.read_bytes(), b"other owner")
                self.assertEqual(attempts[0], self.source)
                self.assertEqual(attempts[1].suffix, ".pending")
                self.repo.finish_publish.assert_called_once()

    def test_failure_after_owned_commit_does_not_make_a_duplicate(self):
        def fail_after_commit(source, target):
            commit(source, target)
            raise PermissionError(errno.EACCES, "simulated late failure")

        with patch("desktop.app.publish.commit", side_effect=fail_after_commit) as attempt:
            with self.assertRaises(PermissionError):
                self.publish()
        attempt.assert_called_once()
        self.assertEqual([path.name for path in self.destination.iterdir()], ["example.bin"])
        self.repo.finish_publish.assert_not_called()
