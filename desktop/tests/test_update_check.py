import json
import os
import unittest
from concurrent.futures import Future
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from desktop.app.update_check import (
    PROJECT_URL,
    RELEASES_URL,
    check_latest_release,
    is_newer_version,
    parse_release_payload,
    parse_version,
    safe_release_url,
    summarize_notes,
)
from desktop.app.ui.settings import ABOUT, SettingsView


class _FakeResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = body
        self.closed = False

    def read(self, size=None):
        return self._body if size is None else self._body[:size]

    def close(self):
        self.closed = True


class _FakeTransport:
    def __init__(self, response):
        self._response = response

    def __call__(self, proxy, *, timeout=8.0, allow_fake_ip=True):
        self.proxy = proxy
        self.timeout = timeout
        return self

    def open(self, url, headers=None, method="GET", timeout=None):
        self.url = url
        self.headers = headers
        return self._response


class _FakePreferences:
    def __init__(self):
        self._values = {
            "themeMode": "system",
            "closeMode": "ask",
            "openMode": "system",
            "openApps": {"video": "", "audio": "", "file": ""},
            "destination": "C:/Downloads",
            "downloadThreads": 8,
            "downloadRetries": 5,
            "autoSortBySuffix": True,
            "savedPathId": None,
            "savedPaths": [],
            "suffixRules": [],
            "proxyMode": "system",
            "proxyAddress": "",
            "torrentSeedMode": "moderate",
            "torrentShareRatio": 1.0,
            "torrentSeedMinutes": 30,
            "torrentUploadLimitKbps": 1500,
            "torrentDownloadLimitKbps": 0,
            "torrentPort": 0,
            "torrentUseProxy": False,
            "torrentTrackers": [],
            "torrentTrackersUpdatedAt": None,
        }

    def get(self, key, default=None):
        return self._values.get(key, default)


class _DummySignal:
    def connect(self, _slot):
        pass


class _FakeController:
    def __init__(self, future):
        self.preferences = _FakePreferences()
        self.snapshot = {
            "product": {"version": "0.2.2", "versionCode": 4},
            "mediaTools": {"ready": True, "source": "bundled", "sourceLabel": "已内置"},
        }
        self.changed = _DummySignal()
        self.connection = _DummySignal()
        self._future = future

    def torrent_tools(self):
        return {"ready": True, "installing": False, "canUninstall": False, "source": "bundled"}

    def cookies(self):
        return {}

    def command_future(self, name, *args, prepare=None):
        assert name == "check_update"
        return self._future


class UpdateCheckTests(unittest.TestCase):
    def test_version_comparison_and_url_safety(self):
        self.assertEqual(parse_version("v0.3.0"), (0, 3, 0))
        self.assertEqual(parse_version("3.0"), (3, 0, 0))
        self.assertTrue(is_newer_version("0.3.0", "0.2.2"))
        self.assertTrue(is_newer_version("3.0.0", "0.3.0"))
        self.assertFalse(is_newer_version("0.2.2", "0.2.2"))
        self.assertFalse(is_newer_version("0.2.1", "0.2.2"))
        self.assertEqual(
            safe_release_url("https://github.com/bielit/shiying-workshop/releases/tag/v0.3.0"),
            "https://github.com/bielit/shiying-workshop/releases/tag/v0.3.0",
        )
        self.assertEqual(safe_release_url("https://evil.example.com/download"), RELEASES_URL)
        self.assertEqual(summarize_notes("line1\n\n  line2  \n"), "line1\nline2")

    def test_parse_and_fetch_latest_release(self):
        payload = {
            "tag_name": "v0.3.0",
            "html_url": "https://github.com/bielit/shiying-workshop/releases/tag/v0.3.0",
            "published_at": "2026-12-11T08:00:00Z",
            "body": "新增磁力下载与关于页。",
        }
        parsed = parse_release_payload(payload, "0.2.2")
        self.assertTrue(parsed["hasUpdate"])
        self.assertEqual(parsed["latestVersion"], "0.3.0")
        self.assertEqual(parsed["publishedDate"], "2026-12-11")
        self.assertEqual(parsed["projectUrl"], PROJECT_URL)

        response = _FakeResponse(200, json.dumps(payload).encode("utf-8"))
        transport = _FakeTransport(response)
        result = check_latest_release("0.2.2", {"mode": "direct"}, transport_cls=transport)
        self.assertTrue(result["hasUpdate"])
        self.assertTrue(response.closed)

        same = check_latest_release(
            "0.3.0",
            {"mode": "direct"},
            transport_cls=_FakeTransport(_FakeResponse(200, json.dumps(payload).encode("utf-8"))),
        )
        self.assertFalse(same["hasUpdate"])

    def test_about_tab_shows_update_result(self):
        app = QApplication.instance() or QApplication([])
        future = Future()
        future.set_result({
            "currentVersion": "0.2.2",
            "latestVersion": "0.3.0",
            "hasUpdate": True,
            "publishedDate": "2026-12-11",
            "notes": "新增磁力下载与关于页面。",
            "releaseUrl": "https://github.com/bielit/shiying-workshop/releases/tag/v0.3.0",
            "projectUrl": PROJECT_URL,
        })
        view = SettingsView(_FakeController(future), lambda: None)
        try:
            view.tabs.setCurrentIndex(ABOUT)
            self.assertNotIn(ABOUT, view.bars)
            self.assertTrue(view.check_update_button.isEnabled())
            view.start_update_check()
            app.processEvents()
            self.assertIn("发现新版本 v0.3.0", view.update_status.text())
            self.assertFalse(view.open_release_button.isHidden())
            self.assertIn("新增磁力下载", view.update_notes.text())
            with patch.object(QApplication.clipboard(), "setText") as copy_mock:
                view.copy_project_url()
                copy_mock.assert_called_once_with(PROJECT_URL)
        finally:
            view.close()
            view.deleteLater()


if __name__ == "__main__":
    unittest.main()
