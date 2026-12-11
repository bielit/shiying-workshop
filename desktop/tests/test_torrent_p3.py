"""P3 acceptance tests for desktop torrent UI, 3B bot magnet guard, and 1A packaging rules."""
import os
import subprocess
import tempfile
import unittest
from concurrent.futures import Future
from copy import deepcopy
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from fastapi.testclient import TestClient
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from desktop.app.automation.api import make_app
from desktop.app.config import DEFAULTS, TORRENT_DEFAULTS
from desktop.app.service import EngineService
from desktop.app.torrent_runtime import WHEEL_FILENAME
from desktop.app.ui.appearance import apply_theme
from desktop.app.ui.library import CollectionCard, Library
from desktop.app.ui.preview import Preview
from desktop.app.ui.queue import QueueView
from desktop.app.ui.settings import TORRENT, SettingsView
from desktop.app.ui.torrent_dialogs import TorrentSelectionDialog, TorrentToolsDialog
from desktop.app.ui.window import Window
from desktop.tests.test_auto_store import MemorySecrets
from shared.engine.runtime_paths import SOURCE_ROOT

WHEEL = SOURCE_ROOT / "desktop" / ".local" / "cache" / WHEEL_FILENAME
VALID_MAGNET = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=SamplePack"


def ensure_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication(["shiying-test"])
    return app


class StubSignal:
    def __init__(self):
        self.slots = []

    def connect(self, fn, *_):
        self.slots.append(fn)

    def emit(self, *args):
        for fn in list(self.slots):
            fn(*args)


class StubFuture:
    def __init__(self, value):
        self._value = value

    def add_done_callback(self, fn):
        fn(self)

    def result(self):
        return self._value


class StubPreferences:
    def __init__(self, data):
        self.data = data

    def get(self, key):
        return self.data[key]

    def update(self, **changes):
        self.data.update(changes)

    def default_file_directory(self):
        return self.data["destination"]


class StubController:
    def __init__(self, root):
        self.changed = StubSignal()
        self.progress = StubSignal()
        self.preview = StubSignal()
        self.preview_error = StubSignal()
        self.preview_cleared = StubSignal()
        self.file_preview = StubSignal()
        self.connection = StubSignal()
        self.lan_changed = StubSignal()
        self.availability = StubSignal()
        self.restore_file = StubSignal()
        self.status = ""
        self.instance_id = "stub-instance"
        self.calls = []
        dest = str(root / "downloads")
        Path(dest).mkdir(parents=True, exist_ok=True)
        settings = dict(DEFAULTS) | {"destination": dest}
        self.preferences = StubPreferences(settings)
        self.snapshot = {
            "product": {"version": "0.2.2"},
            "settings": settings,
            "jobs": [],
            "assets": {"media": [], "file": []},
            "history": [],
            "lan": {"running": False, "address": "", "port": None, "code": None, "deadline": 0, "devices": []},
            "home": {"previews": [], "file": None, "error": {}},
            "toolsReady": True,
            "mediaTools": {"ready": True, "source": "bundled", "sourceLabel": "已内置（完整离线版）",
                           "installing": False, "canUninstall": False},
            "torrentTools": {"ready": False, "bundledAvailable": True, "installing": False,
                             "stage": "idle", "percent": None, "canUninstall": False},
            "torrentSummary": {"metadata": 0, "downloading": 0, "publishing": 0, "seeding": 1},
            "torrentJobs": [
                {
                    "id": "task-await",
                    "origin": "automation",
                    "sourceKind": "magnet",
                    "title": "机器人提交合集",
                    "destination": dest,
                    "contentState": "awaiting_selection",
                    "shareState": "none",
                    "userIntent": "run",
                    "sequential": False,
                    "selectedFiles": 0,
                    "totalFiles": 3,
                    "wantedDone": 0,
                    "wantedTotal": 0,
                    "downloadRate": 0,
                    "uploadRate": 0,
                    "numPeers": 2,
                    "etaSeconds": None,
                    "uploadedBytes": 0,
                    "downloadedBytes": 0,
                    "shareRatio": 0.0,
                    "seedingSeconds": 0.0,
                    "seedRemainingSeconds": None,
                    "errorCode": None,
                    "errorMessage": None,
                    "collectionId": None,
                    "canRetryMetadata": False,
                    "seedMode": "moderate",
                    "createdAt": 1.0,
                    "updatedAt": 1.0,
                },
                {
                    "id": "task-seed",
                    "origin": "desktop",
                    "sourceKind": "file",
                    "title": "经典剧集全套",
                    "destination": dest,
                    "contentState": "published",
                    "shareState": "seeding",
                    "userIntent": "run",
                    "sequential": False,
                    "selectedFiles": 2,
                    "totalFiles": 2,
                    "wantedDone": 2048,
                    "wantedTotal": 2048,
                    "downloadRate": 0,
                    "uploadRate": 512000,
                    "numPeers": 4,
                    "etaSeconds": None,
                    "uploadedBytes": 1024,
                    "downloadedBytes": 2048,
                    "shareRatio": 0.5,
                    "seedingSeconds": 720.0,
                    "seedRemainingSeconds": 1080,
                    "errorCode": None,
                    "errorMessage": None,
                    "collectionId": "col-1",
                    "canRetryMetadata": False,
                    "seedMode": "moderate",
                    "createdAt": 2.0,
                    "updatedAt": 2.0,
                },
            ],
            "torrentCollections": [
                {
                    "id": "col-1",
                    "taskId": "task-seed",
                    "title": "经典剧集全套",
                    "rootPath": str(Path(dest) / "经典剧集全套"),
                    "fileCount": 2,
                    "totalBytes": 2048,
                    "status": "published",
                    "createdAt": 2.0,
                },
            ],
        }
        self._files = [
            {"index": 0, "path": "Season1/ep01.mp4", "size": 1024, "selected": True},
            {"index": 1, "path": "Season1/ep02.mp4", "size": 1024, "selected": True},
            {"index": 2, "path": "Extras/readme.txt", "size": 256, "selected": False},
        ]
        self._col_files = [
            {"id": "f1", "index": 0, "path": "Season1/ep01.mp4",
             "absolutePath": str(Path(dest) / "经典剧集全套" / "Season1" / "ep01.mp4"),
             "size": 1024, "mime": "video/mp4", "status": "published"},
            {"id": "f2", "index": 1, "path": "Season1/ep02.mp4",
             "absolutePath": str(Path(dest) / "经典剧集全套" / "Season1" / "ep02.mp4"),
             "size": 1024, "mime": "video/mp4", "status": "published"},
        ]

    def jobs(self):
        return self.snapshot["jobs"]

    def assets(self, category):
        return self.snapshot["assets"][category]

    def history(self):
        return self.snapshot["history"]

    def lan_state(self):
        return self.snapshot["lan"]

    def cookies(self):
        return {}

    def restore_home(self):
        return None

    def torrent_tools(self):
        return self.snapshot["torrentTools"]

    def torrent_summary(self):
        return self.snapshot["torrentSummary"]

    def torrent_jobs(self):
        return self.snapshot["torrentJobs"]

    def torrent_job(self, task_id):
        return next((row for row in self.snapshot["torrentJobs"] if row["id"] == task_id), None)

    def torrent_collections(self):
        return self.snapshot["torrentCollections"]

    def torrent_tools_install(self):
        self.calls.append(("torrent_tools_install",))

    def torrent_tools_import(self, path):
        self.calls.append(("torrent_tools_import", path))

    def torrent_tools_cancel(self):
        self.calls.append(("torrent_tools_cancel",))

    def torrent_tools_uninstall(self):
        self.calls.append(("torrent_tools_uninstall",))

    def torrent_confirm(self, task_id, indices, destination, sequential):
        self.calls.append(("torrent_confirm", task_id, list(indices), destination, sequential))

    def torrent_action(self, task_id, action):
        self.calls.append(("torrent_action", task_id, action))

    def torrent_collection_files(self, collection_id):
        self.calls.append(("torrent_collection_files", collection_id))
        return list(self._col_files)

    def command(self, name, *args):
        self.calls.append((name, *args))
        if name == "settings_update":
            self.preferences.update(**args[0])
            self.snapshot["settings"].update(args[0])
            self.changed.emit()
        elif name == "auto_desktop_state":
            return {
                "guardrails": {"allowMagnetIntake": False, "settingsRevision": 1, "accepting": True,
                               "maxSizeMb": 50, "maxDurationSeconds": 600, "reuseSeconds": 600,
                               "requestsPerMinute": 30, "keyPerMinute": 20, "callerPerMinute": 10,
                               "maxConcurrent": 2, "callerConcurrent": 1, "ttlMinutes": 60, "tempQuotaMb": 2048},
                "listener": {"running": False, "mode": "loopback", "address": None, "port": None,
                             "tls": False, "baseUrl": None},
                "credentials": {"passwordSet": False, "adminKey": None},
                "keys": [],
            }
        return None

    def command_future(self, name, *args, prepare=None):
        self.calls.append(("future:" + name, *args))
        if name == "torrent_list_files":
            res = {"files": self._files, "offset": 0, "total": len(self._files)}
        elif name == "auto_desktop_state":
            res = self.command("auto_desktop_state")
        else:
            res = {}
        return StubFuture(prepare(res) if prepare else res)


class TorrentP3UiTests(unittest.TestCase):
    def setUp(self):
        self.app = ensure_app()
        self.tmp = tempfile.TemporaryDirectory(prefix="拾影 P3 UI ", ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ctrl = StubController(self.root)

    def test_library_skips_download_broadcasts_but_applies_collection_changes(self):
        library = Library(self.ctrl, lambda *_: None, lambda *_: None)
        self.addCleanup(library.deleteLater)
        library.switch_category("torrent")
        with patch.object(library, "render_rows", wraps=library.render_rows) as render:
            for index in range(200):
                self.ctrl.snapshot["torrentProgress"] = index
                self.ctrl.snapshot["torrentCollections"] = deepcopy(self.ctrl.torrent_collections())
                self.ctrl.changed.emit()
            render.assert_not_called()
            collections = deepcopy(self.ctrl.torrent_collections())
            collections[0]["status"] = "missing"
            self.ctrl.snapshot["torrentCollections"] = collections
            self.ctrl.changed.emit()
            render.assert_called_once()
            library.search.setText("fixture-no-match")
            self.assertEqual(render.call_count, 2)

    def test_waiting_diagnosis_reacts_to_live_counts_and_opens_torrent_settings(self):
        win = Window(self.ctrl)
        self.addCleanup(win.close)
        win.exiting = True
        win.timer.stop()
        win.show()
        row = {"id": "waiting", "contentState": "metadata", "shareState": "none", "userIntent": "run"}
        self.ctrl.snapshot["torrentJobs"].append(row)
        with patch("desktop.app.ui.torrent_dialogs.time.monotonic", return_value=100) as now:
            dialog = TorrentSelectionDialog(win, self.ctrl, row["id"])
            dialog.open()
            self.assertIn("正在向加速节点寻源", dialog.status.text())
            self.assertTrue(dialog.diagnosis.isHidden())
            self.assertTrue(dialog.settings_button.isHidden())

            row.update(listPeers=305, handshakedPeers=0)
            now.return_value = 119
            dialog.refresh()
            self.assertIn("已等待 19 秒 · 已找到 305 个候选地址 · 已握手 0 个", dialog.status.text())
            self.assertTrue(dialog.settings_button.isHidden())
            now.return_value = 120
            for use_proxy, peers, connected, clue in (
                (False, 305, 0, "可能已断种"),
                (True, 305, 0, "已通过代理找到 305 个候选地址"),
                (False, 4, 0, "做一次网络体检"),
                (True, 0, 0, "切回直连"),
                (False, 305, 2, "已与 2 个节点建立连接"),
            ):
                with self.subTest(use_proxy=use_proxy, peers=peers, connected=connected):
                    self.ctrl.preferences.update(torrentUseProxy=use_proxy)
                    row.update(listPeers=peers, handshakedPeers=connected)
                    dialog.refresh()
                    self.assertIn(clue, dialog.diagnosis.text())
                    self.assertTrue(dialog.diagnosis.isVisible())
                    self.assertTrue(dialog.settings_button.isVisible())

            self.ctrl.preferences.update(torrentUseProxy=True)
            row.update(listPeers=305, handshakedPeers=0, usingProxy=False)
            dialog.refresh()
            self.assertIn("加速节点已返回 305 个候选地址", dialog.diagnosis.text())

            row["userIntent"] = "pause"
            dialog.refresh()
            self.assertEqual(dialog.status.text(), "获取文件清单已暂停")
            self.assertTrue(dialog.diagnosis.isHidden())
            self.assertTrue(dialog.settings_button.isHidden())
            row["errorMessage"] = "请检查磁力代理"
            dialog.refresh()
            self.assertTrue(dialog.diagnosis.isHidden())
            self.assertTrue(dialog.settings_button.isVisible())
            dialog.settings_button.click()
            self.assertFalse(dialog.isVisible())
            self.assertIs(win.stack.currentWidget(), win.settings)
            self.assertEqual(win.settings.tabs.currentIndex(), TORRENT)
            self.assertFalse(any(call[0] == "torrent_action" for call in self.ctrl.calls))

    def test_read_only_network_check_displays_queued_result_and_recovers_after_error(self):
        settings = SettingsView(self.ctrl, lambda: None)
        self.addCleanup(settings.close)
        settings.tabs.setCurrentIndex(TORRENT)
        self.assertIsNone(settings.editing)
        self.assertFalse(settings.torrent_proxy.isEnabled())
        self.assertTrue(settings.torrent_diagnose.isEnabled())
        sample = {"level": "warn", "checkedAt": 1.0, "summary": "热门资源可先直连。", "items": [
            {"key": key, "label": title, "status": status, "detail": detail}
            for key, title, status, detail in (
                ("mode", "联网模式", "ok", "直连模式"),
                ("interface", "出口网卡", "info", "系统自动选择"),
                ("trackers", "公开加速节点", "error", "节点没有回应"),
                ("dht", "全网自动寻源", "warn", "部分入口未回应"),
            )
        ]}
        pending = Future()
        with patch.object(self.ctrl, "command_future", return_value=pending) as dispatch:
            settings.torrent_diagnose.click()
            dispatch.assert_called_once()
            self.assertEqual(dispatch.call_args.args, ("torrent_diagnose_network",))
            self.assertIs(dispatch.call_args.kwargs["prepare"](sample), sample)
            self.assertEqual(settings.torrent_diagnose.text(), "正在体检…")
            settings.update_locks()
            self.assertFalse(settings.torrent_diagnose.isEnabled())
            worker = Thread(target=pending.set_result, args=(sample,))
            worker.start()
            worker.join()
            self.assertTrue(settings.torrent_checks.isHidden())
            self.app.processEvents()
            self.assertFalse(settings.torrent_checks.isHidden())
            for row, item, badge in zip(settings.torrent_check_rows, sample["items"],
                                        ("[正常]", "[说明]", "[受阻]", "[注意]")):
                self.assertEqual(tuple(field.text() for field in row), (item["label"], badge, item["detail"]))
            self.assertEqual(settings.torrent_check_summary.text(), "综合建议：热门资源可先直连。")
            self.assertTrue(settings.torrent_diagnose.isEnabled())

            failed = Future()
            failed.set_exception(OSError("internal error"))
            dispatch.return_value = failed
            settings.torrent_diagnose.click()
            self.app.processEvents()
            self.assertTrue(settings.torrent_checks.isHidden())
            self.assertIn("请稍后重试", settings.torrent_check_summary.text())
            self.assertTrue(settings.torrent_diagnose.isEnabled())

    def test_both_themes_dialogs_queue_library_and_settings_lock(self):
        for mode in ("light", "dark"):
            apply_theme(self.app, mode)
            win = Window(self.ctrl)
            def _close_win(w=win):
                w.exiting = True
                w.timer.stop()
                w.close()
            self.addCleanup(_close_win)
            self.assertGreaterEqual(win.active_count(), 1)
            # 1. Preview detects magnet locally without calling backend
            win.preview.input.setPlainText(VALID_MAGNET)
            self.assertEqual(win.preview.parse_button.text(), "解析磁力")
            self.assertFalse(win.preview.direct_button.isEnabled())
            self.assertFalse(any(c[0] == "torrent_add_magnet" for c in self.ctrl.calls))
            win.preview.input.clear()
            self.assertEqual(win.preview.parse_button.text(), "解析网页视频")
            self.assertTrue(win.preview.direct_button.isEnabled())

            # 2. TorrentToolsDialog shows bundled vs online copy
            dlg = TorrentToolsDialog(win, self.ctrl)
            self.assertEqual(dlg.install.text(), "从本地离线包一键启用")
            dlg.close()

            # 3. TorrentSelectionDialog renders tree, keeps hidden selection on filter, and confirms
            sel = TorrentSelectionDialog(win, self.ctrl, "task-await")
            self.app.processEvents()
            self.assertEqual(sel.load_state, "done")
            self.assertEqual(sel.selected, {0, 1})
            self.assertFalse(sel.sequential.isChecked())
            sel.query.setText("ep01")
            self.app.processEvents()
            self.assertEqual(sel.selected, {0, 1})
            sel.query.clear()
            self.app.processEvents()
            sel.sequential.setChecked(True)
            sel.confirm()
            confirm_calls = [c for c in self.ctrl.calls if c[0] == "torrent_confirm"]
            self.assertTrue(confirm_calls)
            self.assertEqual(confirm_calls[-1][1], "task-await")
            self.assertEqual(confirm_calls[-1][2], [0, 1])
            self.assertTrue(confirm_calls[-1][4])

            # 4. Queue torrent sub-tab shows robot awaiting task and seeding card with stop action
            win.queue.locate_torrent("task-seed")
            self.assertIn("task-await", win.queue.torrent_cards)
            self.assertIn("task-seed", win.queue.torrent_cards)
            await_card = win.queue.torrent_cards["task-await"]
            self.assertEqual(await_card.origin.text(), "机器人待确认")
            self.assertTrue(await_card.select.isVisibleTo(await_card))
            seed_card = win.queue.torrent_cards["task-seed"]
            self.assertIn("正在做种", seed_card.share_status.text())
            self.assertIn("最多剩余 18 分钟", seed_card.share_status.text())
            self.assertTrue(seed_card.buttons["stop_seed"].isVisibleTo(seed_card))
            self.assertTrue(seed_card.open_collection.isVisibleTo(seed_card))
            seed_card.buttons["stop_seed"].click()
            self.assertIn(("torrent_action", "task-seed", "stop_seed"), self.ctrl.calls)

            # 5. Library 4A collection card defaults collapsed and expands on demand
            self.assertTrue(win.library.locate_collection("col-1"))
            self.assertEqual(win.library.category, "torrent")
            card = win.library.cards["col-1"]
            self.assertIsInstance(card, CollectionCard)
            self.assertEqual(card.expand.text(), "展开文件")
            card.toggle_files()
            self.assertEqual(card.expand.text(), "收起文件")
            self.assertFalse(card.members_panel.isHidden())
            self.assertEqual(card.members.topLevelItemCount(), 2)
            card.toggle_files()
            self.assertEqual(card.expand.text(), "展开文件")
            self.assertTrue(card.members_panel.isHidden())

            # 6. Settings torrent section enforces edit lock (edit / discard / save)
            win.settings.tabs.setCurrentIndex(TORRENT)
            self.assertFalse(win.settings.seed_mode.isEnabled())
            self.assertFalse(win.settings.torrent_proxy.isChecked())
            win.settings.begin_edit(TORRENT)
            self.assertTrue(win.settings.seed_mode.isEnabled())
            win.settings.seed_mode.setCurrentIndex(win.settings.seed_mode.findData("forever"))
            win.settings.discard_edit()
            self.assertEqual(win.settings.seed_mode.currentData(), "moderate")
            win.settings.begin_edit(TORRENT)
            win.settings.seed_mode.setCurrentIndex(win.settings.seed_mode.findData("stop"))
            win.settings.save_edit()
            self.assertEqual(self.ctrl.preferences.get("torrentSeedMode"), "stop")
            self.assertFalse(win.settings.seed_mode.isEnabled())
            # Reset for next theme iteration
            self.ctrl.preferences.update(torrentSeedMode="moderate")
            self.ctrl.snapshot["settings"]["torrentSeedMode"] = "moderate"

    def test_metadata_error_stops_wait_counter_and_retry_or_recovery_resets_it(self):
        row = {"id": "waiting", "contentState": "queued", "numPeers": 0}
        self.ctrl.snapshot["torrentJobs"].append(row)
        with patch("desktop.app.ui.torrent_dialogs.time.monotonic", return_value=100) as now:
            dialog = TorrentSelectionDialog(None, self.ctrl, row["id"])
            self.addCleanup(dialog.close)
            now.return_value = 152
            dialog.refresh()
            self.assertIn("已等待 52 秒", dialog.status.text())

            for state in ("queued", "metadata"):
                row.update(contentState=state, errorMessage="请检查磁力代理")
                dialog.refresh()
                self.assertEqual(dialog.status.text(), "获取文件清单受阻，请先处理下方提示")
                self.assertEqual(dialog.error.text(), "请检查磁力代理")

            now.return_value = 180
            row.pop("errorMessage")
            dialog.refresh()
            self.assertEqual(dialog.started, 180)
            self.assertIn("已等待 0 秒", dialog.status.text())

            dialog.failure = "上一次操作失败"
            dialog.refresh()
            self.assertNotIn("已等待", dialog.status.text())
            self.assertEqual(dialog.error.text(), "上一次操作失败")
            now.return_value = 200
            dialog.retry_task()
            self.assertIn(("torrent_action", row["id"], "retry_metadata"), self.ctrl.calls)
            self.assertEqual(dialog.started, 200)
            self.assertIn("已等待 0 秒", dialog.status.text())


class TorrentP3BotAndPackagingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="拾影 P3 Bot ", ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.enterContext(patch.dict(os.environ, {"SHIYING_TORRENT_ALLOW_LOOPBACK": "1"}))
        self.svc = EngineService(self.root, secrets=(MemorySecrets(), lambda value, **_: value), autostart=False)
        self.addCleanup(self.svc.close)
        self.base = "http://127.0.0.1:8766"
        self.app = make_app(self.svc, self.base, mode="loopback")
        self.client = TestClient(self.app, base_url=self.base, client=("127.0.0.1", 50000))
        self.admin_password = "Shiying-Admin-Strong-Pass-2026!"
        self.svc.auto_auth.rotate_admin(password=self.admin_password, rotate_key=True)
        self.bot1 = self.svc.auto_auth.issue("QQ群机器人A")["token"]
        self.bot2 = self.svc.auto_auth.issue("QQ群机器人B")["token"]

    def _login_admin(self):
        res = self.client.post("/api/admin/v1/login",
                               json={"password": self.admin_password, "adminKey": ""},
                               headers={"Origin": self.base})
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()["csrfToken"]

    def test_engine_routes_read_only_network_check(self):
        settings_file = self.svc.settings.path
        before = settings_file.read_bytes() if settings_file.is_file() else None
        with (patch("desktop.app.torrent_policy._probe_tracker", return_value=True),
              patch("desktop.app.torrent_policy._probe_dht", return_value=True),
              patch("desktop.app.torrent_worker.detect_outbound_ips", return_value=["192.168.1.2"]),
              patch.object(self.svc.repo, "write") as write):
            result = self.svc.execute("torrent_diagnose_network", [])
            write.assert_not_called()
        self.assertEqual(result["level"], "ok")
        self.assertIsNone(self.svc.torrents._proc)
        self.assertEqual(settings_file.read_bytes() if settings_file.is_file() else None, before)

    def test_3b_bot_magnet_default_closed_admin_toggle_and_owner_isolation(self):
        # 1. Default closed -> 403
        r_closed = self.client.post("/api/auto/v1/torrents", json={"magnet": VALID_MAGNET},
                                    headers={"Authorization": f"Bearer {self.bot1}"})
        self.assertEqual(r_closed.status_code, 403)
        self.assertEqual(r_closed.json()["error"]["code"], "FORBIDDEN")

        # 2. Admin enables allowMagnetIntake via Web Admin API
        csrf = self._login_admin()
        ov = self.client.get("/api/admin/v1/overview")
        self.assertEqual(ov.status_code, 200)
        self.assertIn("torrentTools", ov.json())
        self.assertIn("torrentActiveCount", ov.json())
        st = self.client.get("/api/admin/v1/settings").json()
        self.assertFalse(st["guardrails"]["allowMagnetIntake"])
        rev = st["guardrails"]["settingsRevision"]
        patched = self.client.patch(
            "/api/admin/v1/settings",
            json={"allowMagnetIntake": True, "settingsRevision": rev},
            headers={"Origin": self.base, "X-CSRF-Token": csrf},
        )
        self.assertEqual(patched.status_code, 200, patched.text)
        self.assertTrue(patched.json()["guardrails"]["allowMagnetIntake"])

        # 3. Missing torrent tools -> 503 MEDIA_TOOLS_MISSING
        r_missing = self.client.post("/api/auto/v1/torrents", json={"magnet": VALID_MAGNET},
                                     headers={"Authorization": f"Bearer {self.bot1}"})
        self.assertEqual(r_missing.status_code, 503)
        self.assertEqual(r_missing.json()["error"]["code"], "MEDIA_TOOLS_MISSING")

        # 4. Install real pinned wheel (if cached locally) and verify submission + owner isolation
        if os.name == "nt" and WHEEL.is_file():
            self.svc.torrent_tools.import_wheel(str(WHEEL))
            self.svc.torrent_tools.thread.join(timeout=40)
            self.assertTrue(self.svc.torrent_tools_status()["ready"])
            with patch.object(self.svc.torrents, "add_parsed_magnet", wraps=self.svc.torrents.add_parsed_magnet):
                # Invalid magnet rejected
                r_bad = self.client.post("/api/auto/v1/torrents", json={"magnet": "http://example.com/a.mp4"},
                                         headers={"Authorization": f"Bearer {self.bot1}"})
                self.assertEqual(r_bad.status_code, 422)

                # Valid magnet accepted as pending task (never auto-downloading)
                r_ok = self.client.post("/api/auto/v1/torrents", json={"magnet": VALID_MAGNET},
                                        headers={"Authorization": f"Bearer {self.bot1}"})
                self.assertEqual(r_ok.status_code, 202, r_ok.text)
                body = r_ok.json()
                task_id = body["taskId"]
                self.assertIn(body["state"], ("metadata", "awaiting_selection", "queued"))
                self.assertNotIn("destination", body)

                # Same bot can inspect status
                r_get = self.client.get(f"/api/auto/v1/torrents/{task_id}",
                                        headers={"Authorization": f"Bearer {self.bot1}"})
                self.assertEqual(r_get.status_code, 200, r_get.text)
                self.assertNotEqual(r_get.json()["contentState"], "downloading")

                # Different bot cannot inspect -> 404
                r_other = self.client.get(f"/api/auto/v1/torrents/{task_id}",
                                          headers={"Authorization": f"Bearer {self.bot2}"})
                self.assertEqual(r_other.status_code, 404)

    def test_1a_package_script_syntax_and_flavor_guards(self):
        script = SOURCE_ROOT / "desktop" / "scripts" / "package-win.ps1"
        text = script.read_text("utf-8-sig")
        self.assertIn("--exclude-module', 'libtorrent'", text)
        self.assertIn("desktop.app.torrent_manager", text)
        self.assertIn("desktop.app.ui.torrent_dialogs", text)
        self.assertIn("Assert-TorrentPackage", text)
        if os.name == "nt":
            check = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"$t=$null;$e=$null;[void][System.Management.Automation.Language.Parser]::ParseFile('{script}',[ref]$t,[ref]$e);if($e.Count){{exit 1}}"],
                capture_output=True, timeout=20,
            )
            self.assertEqual(check.returncode, 0, check.stderr.decode("utf-8", "replace"))


if __name__ == "__main__":
    unittest.main()
