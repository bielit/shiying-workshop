import hashlib
import os
import re
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication

from desktop.app.config import find_media_tools, media_tool, prepare_data, tool_names
from desktop.app.controller import Controller
from desktop.app.repository import Conflict, Repository
from desktop.app.service import EngineService
from desktop.app.ui.appearance import apply_theme
from desktop.app.ui.media_tools import MediaToolsDialog
from desktop.app.ui.settings import TOOLS
from desktop.app.ui.window import Window
from desktop.tests.test_desktop_ux import LocalClient, SampleSecrets
from shared.engine.errors import MediaError
from shared.engine.extract import catalog
from shared.engine.probe import NO_WINDOW, probe


class MediaExtensionTests(unittest.TestCase):
    def setUp(self):
        self.tools = [media_tool(name) for name in ("ffmpeg", "ffprobe")]
        temp = tempfile.TemporaryDirectory(prefix="shiying media ")
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name).resolve()
        self.root = self.temp / "data"
        prepare_data(self.root)
        bundle = patch("desktop.app.config.bundled_media_bin", return_value=self.temp / "bundled")
        bundle.start()
        self.addCleanup(bundle.stop)
        system = patch("desktop.app.config.shutil.which", return_value=None)
        system.start()
        self.addCleanup(system.stop)
        env = patch.dict(os.environ, {"SHIYING_ALLOW_LOOPBACK": "1", "QT_QPA_PLATFORM": "offscreen"})
        env.start()
        self.addCleanup(env.stop)
        self.repo = Repository(self.root / "queue.sqlite3")
        self.addCleanup(self.repo.close)
        self.engine = EngineService(self.root, repo=self.repo,
                                    secrets=(SampleSecrets(), lambda value, **_: value), autostart=False)
        self.addCleanup(self.engine.close)
        self.engine.set_proxy("direct", "")
        self.routes = {}
        self.ranges = []
        self.first_block = threading.Event()
        self.server = None

    def serve(self):
        routes, ranges, first_block = self.routes, self.ranges, self.first_block

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                path, mime = routes[self.path]
                size = path.stat().st_size
                match = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
                start, end = (int(match[1]), min(int(match[2] or size - 1), size - 1)) if match else (0, size - 1)
                if match:
                    ranges.append((self.path, start, end))
                self.send_response(206 if match else 200)
                if match:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(end - start + 1))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("ETag", '"test-v1"')
                self.end_headers()
                with path.open("rb") as source:
                    source.seek(start)
                    remaining = end - start + 1
                    try:
                        while remaining:
                            block = source.read(min(remaining, 128 * 1024))
                            self.wfile.write(block)
                            remaining -= len(block)
                            if self.path == "/extension.zip":
                                first_block.set()
                                # Make intermediate download progress observable.
                                if remaining > size * .95:
                                    time.sleep(.004)
                    except ConnectionError:
                        pass

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.shutdown)
        return f"http://127.0.0.1:{self.server.server_port}"

    def wait(self, predicate, timeout=20):
        deadline = time.monotonic() + timeout
        while not predicate() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(predicate(), self.engine.media.status())

    def drain(self):
        def idle():
            self.engine.scheduler.dispatch()
            return not self.engine.scheduler.running and not self.repo.candidates()
        self.wait(idle)

    def synthetic_clip(self):
        path = self.temp / "sample.mp4"
        subprocess.run([str(self.tools[0]), "-v", "error", "-f", "lavfi", "-i",
                        "color=s=64x48:d=0.5", "-f", "lavfi", "-i", "sine=d=0.5",
                        "-c:v", "libx264", "-c:a", "aac", str(path)],
                       check=True, creationflags=NO_WINDOW)
        return path

    def fake_bin(self, path):
        path.mkdir(parents=True, exist_ok=True)
        for name in tool_names():
            binary = path / name
            binary.write_bytes(b"fixture")
            binary.chmod(0o700)
        return path

    def test_detects_pairs_in_order_and_uninstall_is_extension_only(self):
        system = self.fake_bin(self.temp / "system")
        extension = self.root / "extensions" / "ffmpeg" / "bin"
        with patch("desktop.app.config.shutil.which",
                   side_effect=lambda name: str(system / tool_names()[("ffmpeg", "ffprobe").index(name)])):
            self.assertEqual(find_media_tools(self.root)[0], "system")
            self.fake_bin(extension)
            self.assertEqual(find_media_tools(self.root)[0], "extension")
            self.fake_bin(self.temp / "bundled")
            self.assertEqual(find_media_tools(self.root)[0], "bundled")
            with self.assertRaises(Conflict):
                self.engine.uninstall_media()
            (self.temp / "bundled" / tool_names()[0]).unlink()
            self.assertEqual(find_media_tools(self.root)[0], "extension")
            self.engine.uninstall_media()
            self.assertEqual(find_media_tools(self.root)[0], "system")
            with self.assertRaises(Conflict):
                self.engine.uninstall_media()
        self.assertEqual(find_media_tools(self.root), ("missing", None, None))

    def test_missing_tools_native_media_parallel_file_and_precise_errors(self):
        clip = self.synthetic_clip()
        binary = self.temp / "archive.zip"
        binary.write_bytes(b"ordinary file" * 150_000)
        playlist = self.temp / "hls.m3u8"
        playlist.write_text("#EXTM3U\n#EXTINF:1,\nclip.ts\n#EXT-X-ENDLIST\n", encoding="utf-8")
        self.routes.update({"/sample.mp4": (clip, "video/mp4"), "/archive.zip": (binary, "application/zip"),
                            "/hls.m3u8": (playlist, "application/vnd.apple.mpegurl")})
        base = self.serve()
        self.engine.urls(base + "/sample.mp4")
        self.engine.urls(base + "/hls.m3u8")
        file_source = self.engine.probe_file(base + "/archive.zip")
        self.drain()
        parsed = {}
        for row in self.repo.recent_parses():
            source, kind, _, items = self.engine.reopen_parse(row["source"])
            item, = items
            parsed["clip" if item["qualities"][0]["directFile"] else "hls"] = (
                source, kind, item, item["defaultVideo"], item["defaultAudio"], False)
        for action in (
            lambda: self.engine.add_outputs([parsed["clip"]], "mp4_hd", {}),
            lambda: self.engine.add_outputs([parsed["clip"]], "source_copy", {"startMs": 100}),
            lambda: self.engine.add_outputs([parsed["hls"]], "source_copy", {}),
            lambda: self.engine.add_outputs([(*parsed["clip"][:4], "separate", False)], "source_copy", {}),
            lambda: self.engine.local([str(clip)]),
            lambda: self.engine.deliver({"url": "https://example.test/clip", "maxSizeMb": 25}),
        ):
            with self.assertRaises(MediaError) as exc:
                action()
            self.assertEqual(exc.exception.code, "MEDIA_TOOLS_MISSING")
        self.engine.add_outputs([parsed["clip"]], "source_copy", {})
        self.engine.download_file(file_source, binary.name, 4)
        self.drain()
        media, = self.repo.assets("media")
        plain, = self.repo.assets("file")
        self.assertEqual(Path(media["path"]).read_bytes(), clip.read_bytes())
        self.assertEqual((media["mime"], Path(media["path"]).suffix), ("video/mp4", ".mp4"))
        self.assertEqual(Path(plain["path"]).read_bytes(), binary.read_bytes())
        self.assertGreaterEqual(sum(path == "/archive.zip" and end - start > 0 for path, start, end in self.ranges), 4)

    def test_cancel_retry_verify_real_encoders_and_uninstall_preserves_output(self):
        archive = self.temp / "extension.zip"
        with ZipFile(archive, "w", compression=ZIP_DEFLATED, compresslevel=1) as output:
            for tool in self.tools:
                output.write(tool, f"essentials/bin/{tool.name}")
            output.writestr("essentials/bin/ffplay.exe", b"ignored")
        self.routes["/extension.zip"] = (archive, "application/zip")
        url = self.serve() + "/extension.zip"
        with patch.dict(os.environ, {"SHIYING_FFMPEG_EXTENSION_URL": url}):
            self.engine.execute("media_tools_install", [])
            self.assertTrue(self.first_block.wait(5))
            self.engine.execute("media_tools_cancel", [])
            self.wait(lambda: not self.engine.media.status()["installing"])
            self.assertEqual(self.engine.media.status()["stage"], "cancelled")
            self.assertFalse(list((self.root / "extensions").glob(".staging-*")))
            self.engine.execute("media_tools_install", [])
            self.wait(lambda: 0 < (self.engine.media.status()["percent"] or 0) < 100)
            self.wait(lambda: not self.engine.media.status()["installing"])
        status = self.engine.media_status()
        self.assertEqual((status["source"], status["percent"], status["stage"]), ("extension", 100, "installed"))
        self.assertEqual({item.name for item in Path(status["ffmpeg"]).parent.iterdir()}, set(tool_names()))
        clip = self.synthetic_clip()
        source, = self.engine.local([str(clip)])
        self.drain()
        self.engine.convert_local([(source, "mp4_chat", {})])
        row = next(row for row in self.repo.candidates() if row["operation"] == "convert_local")
        claimed = self.repo.claim(row["id"], "converting")
        self.assertFalse(self.engine.media_status()["canUninstall"])
        with self.assertRaises(Conflict):
            self.engine.uninstall_media()
        self.engine.scheduler._run(claimed)
        asset, = self.repo.assets("media")
        saved = Path(asset["path"])
        self.assertEqual(probe(saved, status["ffprobe"])["video"][0]["codec"], "h264")
        self.engine.uninstall_media()
        self.assertEqual(self.engine.media_status()["source"], "missing")
        self.assertEqual(hashlib.sha256(saved.read_bytes()).hexdigest(), asset["sha256"])

    def test_rejects_invalid_pe_and_preserves_preexisting_directory(self):
        target = self.root / "extensions" / "ffmpeg"
        target.mkdir(parents=True)
        marker = target / "existing"
        marker.write_bytes(b"sentinel")
        archive = self.temp / "invalid.zip"
        with ZipFile(archive, "w") as output:
            for name in tool_names():
                output.writestr(f"bin/{name}", b"MZ" + b"\0" * 64)
        self.routes["/invalid.zip"] = (archive, "application/zip")
        with patch.dict(os.environ, {"SHIYING_FFMPEG_EXTENSION_URL": self.serve() + "/invalid.zip"}):
            self.engine.media.start()
            self.wait(lambda: not self.engine.media.status()["installing"])
        self.assertIn("x64", self.engine.media.status()["error"])
        self.assertEqual(marker.read_bytes(), b"sentinel")
        self.assertEqual(list(target.parent.iterdir()), [target])

    def test_dialog_progress_auto_resumes_conversion_and_home_in_both_themes(self):
        app = QApplication.instance() or QApplication([])
        controller = Controller(LocalClient(self.engine))
        self.addCleanup(controller.close)
        with patch("desktop.app.ui.window.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
            window = Window(controller)
        window.show()

        def close():
            window.exiting = True
            window.close()
            window.deleteLater()
            app.sendPostedEvents(None, QEvent.Type.DeferredDelete)

        self.addCleanup(close)
        window.navigate(1)
        app.processEvents()
        self.assertTrue(window.convert.media_hint.isVisible())
        original = self.temp / "拖入 样本.mp4"
        window.convert.add_paths([str(original)])
        dialog, = window.findChildren(MediaToolsDialog)
        self.assertTrue(dialog.install.isEnabled())

        def refresh():
            controller.apply_sync(self.engine.sync(controller.revision))
            for _ in range(5):
                app.processEvents()

        def progress():
            self.engine.media.installing = True
            self.engine.media._progress("download", "正在下载", 41)

        with patch.object(self.engine.media, "start", side_effect=progress):
            dialog.install.click()
        self.assertEqual(dialog.progress.value(), 41)
        self.assertEqual(dialog.dismiss.text(), "取消安装")
        for theme in ("light", "dark"):
            apply_theme(app, theme)
            app.processEvents()
            self.assertFalse(dialog.grab().isNull())
        self.engine.media.installing = False
        self.engine.media._progress("failed", "下载失败")
        refresh()
        self.assertEqual(dialog.install.text(), "一键重试")
        extension = self.fake_bin(self.root / "extensions" / "ffmpeg" / "bin")
        self.engine.media._progress("installed", "音视频扩展包已安装。", 100)
        refresh()
        self.assertEqual(len(window.convert.rows), 1)
        self.assertFalse(window.convert.media_hint.isVisible())
        window.navigate(5)
        window.settings.tabs.setCurrentIndex(TOOLS)
        self.assertIn("已安装（扩展包）", window.settings.media_label.text())
        self.assertTrue(window.settings.media_remove.isEnabled())
        self.engine.uninstall_media()
        refresh()
        self.assertIn("未安装（轻量按需版）", window.settings.media_label.text())
        self.assertTrue(window.settings.media_install.isVisible())
        self.assertFalse(extension.exists())
        self.assertEqual(self.engine.auto_overview()["mediaTools"]["source"], "missing")

        source, = self.repo.submit([("url", "测试", "https://example.test/clip")], {})["sourceIds"]
        items, _ = catalog({"id": "clip", "title": "双轨样本", "formats": [
            {"format_id": "v", "url": "https://example.test/v", "vcodec": "h264", "acodec": "none"},
            {"format_id": "a", "url": "https://example.test/a", "vcodec": "none", "acodec": "aac"},
        ]}, None)
        window.navigate(0)
        controller.preview.emit(source, "url", "测试", items)
        window.preview.submit()
        self.assertTrue(any(item.isVisible() for item in window.findChildren(MediaToolsDialog)))
        self.fake_bin(extension)
        refresh()
        self.assertEqual(sum(row["operation"] == "download_and_convert" for row in self.repo.snapshot()), 1)
