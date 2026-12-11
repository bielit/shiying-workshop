import io
import json
import os
import unittest
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from desktop.app.service import EngineService
from desktop.app.update_check import (
    LATEST_RELEASE_API,
    PROJECT_URL,
    RELEASES_URL,
    is_newer_version,
    parse_release_payload,
    parse_version,
    safe_release_url,
    summarize_notes,
)
from desktop.app.ui.settings import ABOUT, SettingsView


class _Socket:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.sent = bytearray()
        self.closed = False

    def sendall(self, data):
        self.sent.extend(data)

    def makefile(self, *_):
        return io.BytesIO(next(self.responses))

    def close(self):
        self.closed = True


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
            safe_release_url("https://github.com/bielit/zhicun/releases/tag/v0.3.0"),
            "https://github.com/bielit/zhicun/releases/tag/v0.3.0",
        )
        self.assertEqual(safe_release_url("https://evil.example.com/download"), RELEASES_URL)
        for url in (
            "https://github.com/bielit/shiying-workshop/releases/tag/v0.3.0",
            RELEASES_URL + "-other",
            PROJECT_URL + "/issues",
            RELEASES_URL + "/../issues",
            RELEASES_URL + "/%2e%2e/issues",
            RELEASES_URL.replace("github.com", "github.com:8443"),
            RELEASES_URL.replace("github.com", "github.com:bad"),
        ):
            self.assertEqual(safe_release_url(url), RELEASES_URL)
        self.assertEqual(summarize_notes("line1\n\n  line2  \n"), "line1\nline2")

    def test_shared_version_contract(self):
        fixtures = Path(__file__).resolve().parents[2] / "shared/tests/fixtures/update_versions.tsv"
        for row in fixtures.read_text(encoding="utf-8").splitlines():
            if row.startswith("#"):
                continue
            latest, current, valid_latest, valid_current, newer = row.split("\t")
            with self.subTest(latest=latest, current=current):
                self.assertEqual(bool(parse_version(latest)), valid_latest == "1")
                self.assertEqual(bool(parse_version(current)), valid_current == "1")
                self.assertEqual(is_newer_version(latest, current), newer == "1")
                if valid_latest == "0":
                    with self.assertRaises(ValueError):
                        parse_release_payload({"tag_name": latest}, current)

    def test_parse_and_fetch_latest_release(self):
        payload = {
            "tag_name": "v0.3.0",
            "html_url": "https://github.com/bielit/zhicun/releases/tag/v0.3.0",
            "published_at": "2026-12-11T08:00:00Z",
            "body": "新增磁力下载与关于页。",
        }
        parsed = parse_release_payload(payload, "0.2.2")
        self.assertTrue(parsed["hasUpdate"])
        self.assertEqual(parsed["latestVersion"], "0.3.0")
        self.assertEqual(parsed["publishedDate"], "2026-12-11")
        self.assertEqual(parsed["projectUrl"], PROJECT_URL)

        body = json.dumps(payload).encode("utf-8")
        reply = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body)
        for mode, endpoint in (("direct", ("192.0.2.10", 443)),
                               ("system", ("system-proxy.example", 8080)),
                               ("manual", ("manual-proxy.example", 8181))):
            with self.subTest(mode=mode):
                proxy = {"mode": mode}
                if mode == "manual":
                    proxy["url"] = "http://manual-proxy.example:8181"
                sock = _Socket(reply) if mode == "direct" else _Socket(b"HTTP/1.1 200 OK\r\n\r\n", reply)
                tls = SimpleNamespace(wrap_socket=lambda stream, **_: stream)
                service = SimpleNamespace(proxy=lambda: proxy, product={"version": "0.2.2"}, allow_fake_ip=True)
                with (
                    patch("desktop.app.update_check.system_route", return_value="http://system-proxy.example:8080") as resolver,
                    patch("shared.engine.transport.socket.create_connection", return_value=sock) as dial,
                    patch("shared.engine.transport.tls_context", return_value=tls),
                    patch("shared.engine.transport.addresses", return_value=["192.0.2.10"]),
                ):
                    self.assertTrue(EngineService.check_update(service)["hasUpdate"])
                dial.assert_called_once_with(endpoint, 8.0)
                if mode == "system":
                    resolver.assert_called_once_with(LATEST_RELEASE_API)
                else:
                    resolver.assert_not_called()
                self.assertEqual(b"CONNECT api.github.com:443" in sock.sent, mode != "direct")
                self.assertIn(b"GET /repos/bielit/zhicun/releases/latest HTTP/1.1", sock.sent)
                self.assertRegex(sock.sent, rb"(?m)^(?i:user-agent): Zhicun/0\.2\.2\r?$")
                self.assertTrue(sock.closed)
        self.assertFalse(parse_release_payload(payload, "0.3.0")["hasUpdate"])

    def test_about_tab_shows_update_result(self):
        app = QApplication.instance() or QApplication([])
        future = Future()
        future.set_result({
            "currentVersion": "0.2.2",
            "latestVersion": "0.3.0",
            "hasUpdate": True,
            "publishedDate": "2026-12-11",
            "notes": "新增磁力下载与关于页面。",
            "releaseUrl": "https://github.com/bielit/zhicun/releases/tag/v0.3.0",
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
