import hashlib
import os
import random
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QEvent, QMimeData, QPoint, QPointF, QSize, Qt, QUrl
from PySide6.QtGui import QColor, QDragEnterEvent, QDragLeaveEvent, QDropEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (QApplication, QDialog, QDoubleSpinBox, QLabel, QLineEdit,
                               QPlainTextEdit, QPushButton, QScrollArea, QWidget)

from desktop.app.config import FFMPEG, FFPROBE, Settings
from desktop.app.controller import Controller
from desktop.app.lan.server import Network
from desktop.app.repository import Repository, uid
from desktop.app.service import EngineService
from desktop.app.ui.appearance import apply_theme
from desktop.app.ui.common import size, speed
from desktop.app.ui.settings import ABOUT, AUTOMATION, DOWNLOAD, GENERAL, NETWORK, TOOLS
from desktop.app.ui.window import Window
from desktop.app.worker_host import NO_WINDOW
from shared.engine.extract import catalog
from shared.engine.probe import probe


class LocalClient:
    """Exercise the real engine, repository and controller without external network requests."""

    def __init__(self, engine):
        self.engine = engine

    def sync(self, instance=None, revision=None):
        return self.engine.sync(revision if instance == self.engine.instance_id else None)

    def command(self, name, *args, instance=None, revision=None):
        result = self.engine.execute(name, args)
        return {"result": result, "sync": self.sync(instance, revision)}


class SampleSecrets(dict):
    # The fixture only handles synthetic values. It works in Windows runners without a user DPAPI key.
    def read(self, name):
        return self.get(name, "")

    def write(self, name, value):
        self[name] = value

    def clear(self, name):
        self.pop(name, None)


class DesktopUXTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="shiying-desktop-ux-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        env = patch.dict(os.environ, {"SHIYING_DATA_DIR": str(self.root), "QT_QPA_PLATFORM": "offscreen"})
        env.start()
        self.addCleanup(env.stop)
        self.app = QApplication.instance() or QApplication([])
        self.repo = Repository(self.root / "queue.sqlite3")
        self.addCleanup(self.repo.close)
        self.engine = EngineService(self.root, repo=self.repo,
                                    secrets=(SampleSecrets(), lambda value, **_: value), autostart=False)
        self.addCleanup(self.engine.close)
        self.ctrl = Controller(LocalClient(self.engine))
        self.addCleanup(self.ctrl.close)
        with patch("desktop.app.ui.window.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
            self.window = Window(self.ctrl)
        self.window.show()
        self.window.activateWindow()
        self.addCleanup(self.close_window)
        self.app.processEvents()

    def close_window(self):
        self.window.exiting = True
        self.window.close()
        self.window.deleteLater()
        # Let any pending I/O finish while its Qt signal receivers still exist.
        self.ctrl.close()
        self.app.processEvents()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def sync(self, *, reset=False):
        self.ctrl.apply_sync(self.engine.sync(None if reset else self.ctrl.revision))
        self.app.processEvents()

    def wait_for(self, predicate, timeout=4):
        deadline = time.monotonic() + timeout
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.01)
        self.assertTrue(predicate(), "等待界面状态超时")

    def probe(self, kind="url", url="https://x.com/user/status/123456"):
        source = self.repo.submit([(kind, "样本链接", url)], {})["sourceIds"][0]
        return next(row for row in self.repo.snapshot() if row["source"] == source)

    def test_vector_artwork_updates_across_themes_and_dpr(self):
        def luminance(color):
            channels = (color.redF(), color.greenF(), color.blueF())
            linear = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in channels]
            return sum(channel * factor for channel, factor in zip(linear, (0.2126, 0.7152, 0.0722)))

        pages = (self.window.preview, self.window.convert, self.window.queue, self.window.library,
                 self.window.lan, self.window.settings)
        targets = (pages[0].empty, pages[1].drop_area, pages[2].empty["outputs"], pages[3],
                   pages[4].loading, pages[5].bars[GENERAL][0].parentWidget())
        snapshots = []
        for theme, rail, card in (("light", "#eceff4", "#ffffff"), ("dark", "#131418", "#21232a")):
            apply_theme(self.app, theme)
            sheet = self.app.styleSheet().lower()
            for retired in ("#101711", "#1c251e", "#18211a", "#345a46"):
                self.assertNotIn(retired, sheet)
            images = []
            for button, page, target in zip(self.window.buttons, pages, targets):
                self.assertIsNotNone(page.layout())
                artwork = next(widget for widget in target.findChildren(QLabel) if widget.property("svgIcon"))
                nav = button.icon().pixmap(QSize(18, 18), 2)
                self.assertEqual(nav.size(), QSize(36, 36))
                self.assertEqual(nav.devicePixelRatio(), 2)
                for pixmap, background in ((nav, rail), (artwork.pixmap(), card)):
                    image = pixmap.toImage()
                    self.assertFalse(image.isNull())
                    pixels = [image.pixelColor(x, y) for y in range(image.height()) for x in range(image.width())]
                    ink = max(pixels, key=QColor.alpha)
                    self.assertGreater(ink.alpha(), 180)
                    low, high = sorted((luminance(ink), luminance(QColor(background))))
                    self.assertGreaterEqual((high + .05) / (low + .05), 4.5)
                    images.append(image)
            snapshots.append(images)
        self.assertTrue(all(light != dark for light, dark in zip(*snapshots)))

    @staticmethod
    def preview_item():
        return {"id": "sample", "title": "解析作品标题", "label": "视频", "durationMs": 1200,
                "selected": True, "qualities": [], "audioTracks": []}

    def fail_probe(self, row):
        self.repo.change(row["id"], row["attempt"], state="failed", details={
            "errorMessage": "需要登录", "debug": {"stage": "extract", "rawType": "X_LOGIN_HINT"}})
        self.sync()

    def complete_preview(self, row):
        item = self.preview_item()
        self.repo.metadata(row, [item])
        self.repo.change(row["id"], row["attempt"], state="completed")
        self.engine.notify("preview", [row["source"], "url", row["label"], [item]])
        self.sync()

    def test_new_preview_and_reopened_history_clear_errors_without_snapshot_replay(self):
        view = self.window.preview
        failure = self.probe()
        self.fail_probe(failure)
        self.assertEqual(view.notice.text(), "需要登录")
        self.assertFalse(view.diagnostic_button.isHidden())
        self.ctrl.command("import_cookies", "# Netscape HTTP Cookie File\n.x.com\tTRUE\t/\tTRUE\t0\ttest\tsample\n")
        self.assertEqual(self.ctrl.cookies(), {"x.com": 1})
        view.input.setPlainText("https://x.com/user/status/123456")
        original_urls = self.ctrl.urls

        def submit(text):
            self.assertNotIn("需要登录", view.notice.text())
            self.assertTrue(view.diagnostic_button.isHidden())
            original_urls(text)

        with patch.object(self.ctrl, "urls", side_effect=submit):
            view.parse()
        self.sync(reset=True)
        self.assertTrue(view.diagnostic_button.isHidden())
        successful = self.repo.snapshot()[0]
        self.complete_preview(successful)
        self.assertEqual(view.notice.text(), "")
        self.assertEqual(self.repo.latest_preview_error(), {})
        self.sync(reset=True)
        self.assertTrue(view.diagnostic_button.isHidden())
        self.fail_probe(self.probe())
        self.window.navigate(self.window.stack.indexOf(self.window.queue))
        self.window.queue.tabs.setCurrentIndex(1)
        self.window.queue.cards[successful["id"]][0].reopen_button.click()
        self.assertIs(self.window.stack.currentWidget(), view)
        self.assertEqual(view.notice.text(), "")
        self.sync(reset=True)
        self.assertEqual(view.notice.text(), "")
        self.assertTrue(view.diagnostic_button.isHidden())

    def test_file_preview_also_supersedes_older_failure_even_after_cleanup(self):
        view = self.window.preview
        self.fail_probe(self.probe())
        original_probe_file = self.ctrl.probe_file

        def probe_file(url):
            self.assertTrue(view.diagnostic_button.isHidden())
            self.assertNotIn("需要登录", view.notice.text())
            return original_probe_file(url)

        with patch.object(self.ctrl, "probe_file", side_effect=probe_file):
            view.open_file_link("https://example.com/data.zip")
        row = self.repo.snapshot()[0]
        info = {"filename": "data.zip", "sizeBytes": 2**20, "supportsMultiThread": True}
        self.repo.change(row["id"], row["attempt"], state="completed", details={"filePreview": info})
        self.engine.notify("file_preview", [row["source"], info])
        self.sync()
        self.assertEqual(view.notice.text(), "")
        self.assertIn("1 MB", view.file_meta.text())
        self.repo.delete_job(row["id"])
        self.assertEqual(self.repo.latest_preview_error(), {})
        self.sync(reset=True)
        self.assertTrue(view.diagnostic_button.isHidden())

    def make_asset(self, filename, size_bytes, date, *, category="file"):
        source = self.probe("file" if category == "file" else "url")["source"]
        operation = "download_file" if category == "file" else "download_and_convert"
        job = self.repo.enqueue(source, "", operation, {"title": filename})
        path = self.root / "downloads" / filename
        path.parent.mkdir(exist_ok=True)
        payload = b"a" * size_bytes
        path.write_bytes(payload)
        asset = uid()
        kind, mime = ("file", "application/zip") if category == "file" else ("video", "video/mp4")
        self.repo.finish_publish(job, 0, {"id": asset, "kind": kind, "path": str(path), "name": filename,
            "mime": mime, "sizeBytes": size_bytes, "durationMs": None, "sha256": hashlib.sha256(payload).hexdigest(),
            "createdAt": date, "category": category})
        return job, asset, path

    def test_queue_tabs_filter_titles_filenames_and_links_and_clear_independently(self):
        parsed = self.probe("file", "https://example.com/archive.zip?sample=query-value")
        self.repo.change(parsed["id"], 0, state="completed", details={"filePreview": {"filename": "档案.zip"}})
        job, asset, path = self.make_asset("完成的下载.zip", 12, "2026-01-01T00:00:00+00:00")
        self.sync()
        view = self.window.queue
        self.window.navigate(self.window.stack.indexOf(self.window.queue))
        self.assertEqual(view.tabs.currentIndex(), 0)
        self.assertEqual(view.tabs.tabText(0), "下载与转换（1）")
        self.assertEqual(view.tabs.tabText(1), "解析记录（2）")
        output_card = view.cards[job][0]
        parse_card = view.cards[parsed["id"]][0]
        self.assertTrue(output_card.isVisible())
        view.search.setText("完成的下载")
        self.assertFalse(output_card.isHidden())
        self.assertTrue(parse_card.isHidden())
        view.tabs.setCurrentIndex(1)
        view.search.setText("档案.zip")
        self.assertFalse(parse_card.isHidden())
        view.search.setText("QUERY-VALUE")
        self.wait_for(lambda: not parse_card.isHidden())
        view.search.setText("没有匹配项")
        self.assertTrue(view.empty["parses"].isVisible())
        with patch("desktop.app.ui.queue.confirm", return_value=True):
            view.clear_buttons["parses"].click()
        self.assertNotIn(parsed["id"], view.cards)
        self.assertIn(job, view.cards)
        self.assertEqual(self.ctrl.assets("file")[0]["id"], asset)
        self.assertTrue(path.is_file())

    def test_size_speed_and_advanced_labels(self):
        self.assertEqual([size(value) for value in (7, 512 * 1024, 2**20, 2**30)],
                         ["7 B", "512 KB", "1 MB", "1 GB"])
        rates = [speed(value) for value in (7, 850 * 1024, round(12.6 * 2**20), 2**30)]
        self.assertEqual(rates, ["7 B/s", "850 KB/s", "12.6 MB/s", "1 GB/s"])
        self.assertNotIn("兆字节", " ".join(rates))
        view = self.window.preview
        self.assertEqual(view.fields["videoKbps"][0].text(), "视频码率 (kbps)")
        self.assertEqual(view.fields["fps"][0].text(), "帧率 (FPS)")

    def test_lan_navigation_ignores_late_load_and_releases_ui_while_listener_stays_up(self):
        view = self.window.lan
        view.idle.setInterval(100)
        gate, started = threading.Event(), threading.Event()
        network = Network("127.0.0.1", 8)
        self.addCleanup(gate.set)

        def slow_networks():
            started.set()
            if not gate.wait(3):
                raise OSError("测试网卡扫描超时")
            return [{"address": network.address, "prefix": network.prefix}]

        with (patch.object(self.engine, "networks", side_effect=slow_networks),
              patch("desktop.app.lan.server.private_networks", return_value=[network])):
            lan_index = self.window.stack.indexOf(view)
            settings_index = self.window.stack.indexOf(self.window.settings)
            self.window.buttons[lan_index].click()
            self.assertIs(self.window.stack.currentWidget(), view)
            self.assertEqual(view.loading.text(), "正在加载手机联动状态…")
            self.assertTrue(view.loading.isVisible())
            self.wait_for(started.is_set)
            for index in (0, 1, 2, 3, settings_index):
                self.window.buttons[index].click()
                self.assertEqual(self.window.stack.currentIndex(), index)
                self.assertFalse(gate.is_set())
            gate.set()
            self.wait_for(lambda: not view.idle.isActive())
            self.assertIsNone(view.state)
            self.assertEqual(self.window.stack.currentIndex(), settings_index)
            self.window.buttons[lan_index].click()
            self.wait_for(lambda: view.state is not None and not view.pending)
            self.assertEqual(view.host.currentText(), network.address)
            with socket.socket() as available:
                available.bind((network.address, 0))
                port = available.getsockname()[1]
            view.port.setValue(port)
            view.switch.click()
            self.wait_for(lambda: view.issue_button.isEnabled())
            view.issue_button.click()
            self.wait_for(lambda: view.qr.pixmap() is not None and not view.qr.pixmap().isNull())
            self.assertTrue(view.pair_card.isVisible())
            self.window.buttons[0].click()
            self.wait_for(lambda: view.state is None)
            self.assertEqual(view.host.count(), 0)
            self.assertTrue(view.qr.pixmap() is None or view.qr.pixmap().isNull())
            self.assertEqual(view.code.text(), "")
            self.assertTrue(self.engine.lan.running())
            with socket.create_connection((network.address, port), timeout=1):
                pass
            self.window.buttons[lan_index].click()
            self.wait_for(lambda: view.state is not None and view.state["running"])
            self.assertTrue(view.pair_card.isVisible())
            self.engine.lan.close()

    def test_original_switch_submits_source_copy_and_restores_preset_and_fields(self):
        row = self.probe()
        self.complete_preview(row)
        view = self.window.preview
        self.assertEqual(view.preset_combo.count(), 6)
        self.assertTrue(view.keep_original.isChecked())
        self.assertEqual(view.preset_combo.currentData(), "mp4_hd")
        self.assertFalse(view.preset_combo.isEnabled())
        self.assertFalse(view.advanced_panel.isEnabled())
        self.assertFalse(view.advanced_toggle.isEnabled())
        view.submit_button.click()
        job = next(row for row in self.repo.snapshot() if row["operation"] == "download_and_convert")
        self.assertEqual(job["options"]["presetId"], "source_copy")
        self.assertEqual(job["options"]["advanced"], {})
        view.keep_original.click()
        self.assertTrue(view.preset_combo.isEnabled())
        self.assertTrue(view.advanced_panel.isEnabled())
        self.assertEqual(view.preset_combo.currentData(), "mp4_hd")
        view.set_preset("mp4_chat")
        view.fields["videoKbps"][1].setText("1234")
        view.keep_original.click()
        view.keep_original.click()
        self.assertEqual(view.preset_combo.currentData(), "mp4_chat")
        self.assertEqual(view.fields["videoKbps"][1].text(), "1234")

    def test_preview_reports_source_and_expected_suffix_after_quality_and_audio_changes(self):
        formats = [
            {"format_id": "hd", "url": "https://example.com/hd", "ext": "mp4", "height": 1080,
             "vcodec": "avc1.640028", "acodec": "mp4a.40.2"},
            {"format_id": "sd", "url": "https://example.com/sd", "ext": "webm", "height": 480,
             "vcodec": "vp09.00.31", "acodec": "opus"},
            {"format_id": "audio", "url": "https://example.com/audio", "ext": "m4a", "abr": 160,
             "vcodec": "none", "acodec": "mp4a.40.2"},
        ]
        items, _ = catalog({"id": "media", "title": "编码预览样本", "formats": formats})
        row = self.probe()
        self.repo.metadata(row, items)
        self.repo.change(row["id"], row["attempt"], state="completed")
        self.sync(reset=True)
        view = self.window.preview
        _, _, item, selected, quality, audio, _, pane = view.rows[0]
        self.assertEqual(item["sourceExt"], "mp4")
        self.assertEqual(item["qualities"][0]["vcodec"], "avc1.640028")
        self.assertEqual(item["audioTracks"][0]["ext"], "m4a")
        self.assertEqual(item["audioTracks"][0]["acodec"], "mp4a.40.2")
        info = pane.findChild(QLabel, "sourceFormat")
        self.assertEqual(info.text(), ".mp4 · H.264/AAC")
        self.assertIn("预计保存为 .mp4", view.format_info.text())
        quality.setCurrentIndex(quality.findData("sd"))
        self.assertEqual(info.text(), ".webm · VP9/Opus")
        self.assertIn("预计保存为 .webm", view.format_info.text())
        audio.setCurrentIndex(next(i for i in range(1, audio.count()) if audio.itemData(i) == "audio"))
        self.assertEqual(audio.currentData(), "audio")
        self.assertEqual(info.text(), ".webm + .m4a · VP9/AAC")
        self.assertIn("预计保存为 .mkv", view.format_info.text())
        view.format_button.click()
        dialog = view.findChild(QDialog)
        self.assertTrue(dialog.isVisible())
        detail = dialog.findChild(QPlainTextEdit).toPlainText()
        for part in ("编码预览样本", "原始封装 .webm + .m4a", "视频 VP9 · 音频 AAC", "预计后缀 .mkv", "通用高清 MP4"):
            self.assertIn(part, detail)
        dialog.accept()
        selected.setChecked(False)
        self.assertFalse(view.format_button.isEnabled())

    def make_media(self, name, *arguments):
        output = self.root / name
        result = subprocess.run([str(FFMPEG), "-nostdin", "-v", "error", *arguments, str(output)],
                                capture_output=True, timeout=30, creationflags=NO_WINDOW)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        return output

    def test_convert_page_probes_batch_publishes_video_and_audio_and_reloads_asset(self):
        video = self.make_media("样本.mkv", "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=24",
                                "-f", "lavfi", "-i", "sine=sample_rate=48000", "-t", "1.2",
                                "-c:v", "mpeg4", "-c:a", "aac")
        video_copy = self.make_media("另一个.mp4", "-i", str(video), "-c", "copy")
        wave = self.make_media("纯音乐.wav", "-f", "lavfi", "-i", "sine=sample_rate=48000", "-t", "1.2")
        another_wave = self.root / "第二首.wav"
        another_wave.write_bytes(wave.read_bytes())
        text = self.root / "文本.txt"
        text.write_text("测试材料", encoding="utf-8")
        picture = self.make_media("静态.png", "-f", "lavfi", "-i", "color=size=32x32", "-frames:v", "1", "-threads", "1")
        damaged = self.root / "损坏.mp4"
        damaged.write_bytes(b"broken media")
        missing = self.root / "不存在.mp4"
        paths = [video, video_copy, wave, another_wave, text, picture, damaged, missing]
        self.assertEqual([item.text() for item in self.window.buttons],
                         ["首页抓取", "格式转换", "任务队列", "成品库", "手机联动", "设置"])
        self.assertIsNone(self.window.preview.findChild(QWidget, "dropArea"))
        view = self.window.convert
        self.window.buttons[1].click()
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(path)) for path in paths])
        enter = QDragEnterEvent(QPoint(10, 10), Qt.DropAction.CopyAction, mime,
                                Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(view.drop_area, enter)
        self.assertTrue(enter.isAccepted())
        self.assertIs(view.drop_area.property("dragActive"), True)
        QApplication.sendEvent(view.drop_area, QDragLeaveEvent())
        self.assertIs(view.drop_area.property("dragActive"), False)
        QApplication.sendEvent(view.drop_area, enter)
        drop = QDropEvent(QPointF(10, 10), Qt.DropAction.CopyAction, mime,
                          Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(view.drop_area, drop)
        self.assertTrue(drop.isAccepted())
        self.assertIs(view.drop_area.property("dragActive"), False)
        self.assertEqual(len(view.rows), len(paths))
        self.assertIn("8 个待探测", view.count.text())
        self.engine.scheduler.thread.start()
        self.ctrl.start_polling()
        self.wait_for(lambda: all(row.details is not None for row in view.rows.values()), timeout=20)
        rows = {row.path: row for row in view.rows.values()}
        video_row, audio_row = rows[video], rows[wave]
        self.assertIn("视频 · 原后缀 .mkv", video_row.summary.text())
        self.assertIn("96 × 64", video_row.summary.text())
        self.assertIn("24 帧/秒", video_row.summary.text())
        self.assertIn("AAC", video_row.summary.text())
        self.assertIn("纯音频 · 原后缀 .wav", audio_row.summary.text())
        self.assertIn("1 声道", audio_row.summary.text())
        self.assertEqual([video_row.target.itemData(i) for i in range(video_row.target.count())],
                         ["mp4_hd", "mp4_chat", "audio_mp3", "audio_m4a", "gif_clip", "source_copy"])
        self.assertEqual([audio_row.target.itemData(i) for i in range(audio_row.target.count())],
                         ["audio_mp3", "audio_m4a", "source_copy"])
        for path, reason in ((text, "非音视频文件"), (picture, "静态图片文件"),
                             (damaged, "文件已损坏"), (missing, "文件找不到")):
            sample = rows[path]
            self.assertIn(f"不支持转换 · {reason}", sample.warning.text())
            self.assertFalse(sample.selected.isChecked() or sample.selected.isEnabled() or sample.target.isEnabled())
        self.assertIn("已选 4 个可转换，4 个不支持转换", view.count.text())
        view.batch.activated.emit(view.batch.findData("mp4_chat"))
        self.assertEqual(video_row.target.currentData(), "mp4_chat")
        self.assertEqual(rows[video_copy].target.currentData(), "mp4_chat")
        self.assertEqual(audio_row.target.currentData(), "audio_mp3")
        combo = video_row.target
        combo.setFocus(Qt.FocusReason.TabFocusReason)
        self.wheel(combo, -120)
        self.assertEqual(combo.currentData(), "mp4_chat")
        QTest.mouseClick(combo, Qt.MouseButton.LeftButton)
        self.app.processEvents()
        combo.hidePopup()
        self.app.processEvents()
        self.wheel(combo, -120)
        self.assertEqual(combo.currentData(), "audio_mp3")
        combo.setCurrentIndex(combo.findData("mp4_hd"))
        rows[video_copy].target.setCurrentIndex(rows[video_copy].target.findData("source_copy"))
        rows[another_wave].target.setCurrentIndex(rows[another_wave].target.findData("audio_m4a"))
        view.advanced_toggle.click()
        self.assertTrue(view.advanced_panel.isVisible())
        view.fields["maxWidth"][1].setText("80")
        self.assertIn(self.ctrl.preferences.get("destination"), view.destination.text())
        destination = self.root / "成果"
        destination.mkdir()
        with patch("desktop.app.ui.convert.QFileDialog.getExistingDirectory", return_value=str(destination)):
            view.choose_destination()
        view.start.click()
        self.assertIn("已加入 4 项", view.feedback.text())
        self.assertEqual(len(view.rows), 4)
        view.clear_unsupported.click()
        self.assertEqual(len(view.rows), 0)
        self.wait_for(lambda: len(self.ctrl.assets("media")) == 4, timeout=30)
        assets = {asset["name"]: asset for asset in self.ctrl.assets("media")}
        for name, vcodec, acodec in (("样本.mp4", "h264", "aac"), ("另一个.mp4", "mpeg4", "aac"),
                                     ("纯音乐.mp3", None, "mp3"), ("第二首.m4a", None, "aac")):
            self.assertTrue((destination / name).is_file(), assets)
            info = probe(destination / name, str(FFPROBE))
            self.assertEqual([track["codec"] for track in info["video"]], [vcodec] if vcodec else [])
            self.assertEqual([track["codec"] for track in info["audio"]], [acodec])
            if name == "样本.mp4":
                self.assertEqual(info["video"][0]["width"], 80)
        self.window.navigate(self.window.stack.indexOf(self.window.library))
        asset = assets["纯音乐.mp3"]
        card = self.window.library.cards[asset["id"]]
        next(control for control in card.findChildren(QPushButton) if control.text() == "再转码").click()
        self.assertIs(self.window.stack.currentWidget(), view)
        loaded, = view.rows.values()
        self.assertEqual(loaded.path, destination / "纯音乐.mp3")
        self.wait_for(lambda: loaded.selected.isEnabled(), timeout=12)
        view.remove(loaded)
        view.add_paths([str(wave)])
        remux, = view.rows.values()
        self.wait_for(lambda: remux.selected.isEnabled(), timeout=12)
        remux.target.setCurrentIndex(remux.target.findData("source_copy"))
        view.start.click()
        self.wait_for(lambda: len(self.ctrl.assets("media")) == 5, timeout=15)
        audio = probe(destination / "纯音乐.wav", str(FFPROBE))
        self.assertEqual(audio["audio"][0]["codec"], "pcm_s16le")
        self.assertFalse(audio["video"])

    def test_initial_page_is_lazy_and_24_searches_reuse_library_cards(self):
        self.assertEqual(len(self.window._pages), 1)
        assets = {}
        for index in range(24):
            _, asset_id, _ = self.make_asset(f"saved-{index:02}.mp4", 5,
                                             "2026-01-01T00:00:00+00:00", category="media")
            assets[index] = asset_id
        self.sync()
        self.assertEqual(len(self.window._pages), 1)
        self.window.buttons[3].click()
        library = self.window.library
        self.assertEqual(len(self.window._pages), 2)
        original = library.cards.copy()
        self.assertEqual(len(original), 24)
        indexes = list(assets)
        random.Random(18419).shuffle(indexes)
        for index in indexes:
            library.search.setText(f"saved-{index:02}")
            self.assertEqual(list(library.cards), [assets[index]])
            self.assertIs(library.cards[assets[index]], original[assets[index]])
        library.search.clear()
        self.assertEqual(library.cards, original)

    def test_queue_opens_matching_library_section_clears_filter_scrolls_and_highlights(self):
        media_job, media, _ = self.make_asset("原始影片.mp4", 10, "2026-01-01T00:00:00+00:00", category="media")
        file_job, asset, _ = self.make_asset("目标.zip", 13, "2026-01-01T00:00:00+00:00")
        for index in range(10):
            self.make_asset(f"额外文件{index}.zip", 15, "2026-02-01T00:00:00+00:00")
        self.sync()
        library = self.window.library
        library.search.setText("原始影片")
        self.window.navigate(self.window.stack.indexOf(self.window.queue))
        self.window.queue.cards[file_job][0].asset_button.click()
        self.app.processEvents()
        self.assertIs(self.window.stack.currentWidget(), library)
        self.assertEqual(library.category, "file")
        self.assertTrue(library.section_buttons["file"].isChecked())
        self.assertEqual(library.search.text(), "")
        self.assertEqual(library.located, asset)
        self.assertTrue(library.cards[asset].property("located"))
        self.wait_for(lambda: library.scroll.verticalScrollBar().value() > 0)
        self.window.navigate(self.window.stack.indexOf(self.window.queue))
        self.window.queue.cards[media_job][0].asset_button.click()
        self.assertEqual(library.category, "media")
        self.assertTrue(library.cards[media].property("located"))

    def test_library_all_five_sort_orders(self):
        for name, count, day in (("Charlie.zip", 10, 1), ("Alpha.zip", 20, 2), ("Bravo.zip", 5, 3)):
            self.make_asset(name, count, f"2026-01-0{day}T00:00:00+00:00")
        self.sync()
        library = self.window.library
        library.switch_category("file")
        names = {asset["id"]: asset["name"][0] for asset in self.ctrl.assets("file")}
        expected = ("BAC", "CAB", "ACB", "BCA", "ABC")
        for index, order in enumerate(expected):
            with self.subTest(sort=library.sort.itemText(index)):
                library.sort.setCurrentIndex(index)
                self.assertEqual("".join(names[asset] for asset in library.cards), order)

    def test_settings_tabs_lock_discard_validate_and_persist(self):
        self.window.navigate(self.window.stack.indexOf(self.window.settings))
        view = self.window.settings
        self.assertEqual([view.tabs.tabText(i) for i in range(view.tabs.count())],
                         ["常规与外观", "下载与路径", "网络与登录", "自动化与机器人", "工具", "磁力下载", "关于"])
        for index, field in ((GENERAL, view.theme), (DOWNLOAD, view.default_path), (NETWORK, view.mode),
                             (AUTOMATION, view.auto_accepting)):
            view.tabs.setCurrentIndex(index)
            self.assertFalse(field.isEnabled())
            self.assertTrue(view.bars[index][1].isEnabled())
        view.tabs.setCurrentIndex(TOOLS)
        self.assertNotIn(TOOLS, view.bars)
        view.tabs.setCurrentIndex(ABOUT)
        self.assertNotIn(ABOUT, view.bars)
        view.tabs.setCurrentIndex(DOWNLOAD)
        feedback, edit, save, undo = view.bars[DOWNLOAD]
        threads = view.download_spins["downloadThreads"]
        original = threads.value()
        edit.click()
        self.assertTrue(save.isVisible())
        self.assertEqual(save.text(), "确认更改")
        self.assertEqual((undo.text(), undo.property("role")), ("撤销", "undo"))
        for theme, color in (("light", "#dc2626"), ("dark", "#ff6b6b")):
            apply_theme(self.app, theme)
            self.assertIn(color, self.app.styleSheet())
        threads.setValue(original + 1)
        view.automatic.setChecked(not view.automatic.isChecked())
        view.tabs.setCurrentIndex(GENERAL)
        self.assertTrue(view.draft_notice.isVisible())
        self.assertEqual(threads.value(), original + 1)
        view.tabs.setCurrentIndex(DOWNLOAD)
        undo.click()
        self.assertEqual(threads.value(), original)
        self.assertEqual(view.automatic.isChecked(), self.ctrl.preferences.get("autoSortBySuffix"))
        self.assertFalse(threads.isEnabled())
        edit.click()
        threads.setValue(original + 2)
        save.click()
        self.assertFalse(threads.isEnabled())
        self.assertIn("已保存", feedback.text())
        saved = Settings(self.root / "settings.json")
        self.assertEqual(saved.get("downloadThreads"), original + 2)
        view.tabs.setCurrentIndex(NETWORK)
        feedback, edit, save, undo = view.bars[NETWORK]
        self.assertTrue(view.test_button.isEnabled())
        self.assertFalse(view.import_button.isEnabled())
        edit.click()
        view.mode.setCurrentIndex(view.mode.findData("manual"))
        view.address.setText("地址无效")
        save.click()
        self.assertTrue(view.mode.isEnabled())
        self.assertIn("代理地址无效", feedback.text())
        self.assertEqual(self.ctrl.preferences.get("proxyMode"), "system")
        undo.click()
        self.assertEqual(view.mode.currentData(), "system")
        self.assertFalse(view.address.isEnabled())

    def wheel(self, control, delta):
        position = control.rect().center()
        event = QWheelEvent(QPointF(position), QPointF(control.mapToGlobal(position)), QPoint(),
                            QPoint(0, delta), Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                            Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(control, event)

    def test_wheel_requires_left_click_and_focus_for_combo_and_both_spin_types(self):
        self.window.navigate(self.window.stack.indexOf(self.window.settings))
        view = self.window.settings
        view.tabs.setCurrentIndex(GENERAL)
        view.bars[GENERAL][1].click()
        combo = view.theme
        combo.setCurrentIndex(1)
        combo.setFocus(Qt.FocusReason.TabFocusReason)
        self.wheel(combo, -120)
        self.assertEqual(combo.currentIndex(), 1)
        QTest.mouseClick(combo, Qt.MouseButton.LeftButton)
        self.app.processEvents()
        combo.hidePopup()
        self.app.processEvents()
        self.assertTrue(combo.hasFocus())
        self.wheel(combo, -120)
        self.assertEqual(combo.currentIndex(), 2)
        view.close_mode.setFocus(Qt.FocusReason.TabFocusReason)
        combo.setFocus(Qt.FocusReason.TabFocusReason)
        self.wheel(combo, 120)
        self.assertEqual(combo.currentIndex(), 2)
        view.bars[GENERAL][3].click()
        view.tabs.setCurrentIndex(DOWNLOAD)
        view.bars[DOWNLOAD][1].click()
        spin = view.download_spins["downloadThreads"]
        scroll = view.tabs.currentWidget().findChild(QScrollArea)
        self.window.resize(795, 610)
        self.app.processEvents()
        scroll.verticalScrollBar().setValue(0)
        before = spin.value()
        self.wheel(spin, -120)
        self.assertEqual(spin.value(), before)
        self.assertGreater(scroll.verticalScrollBar().value(), 0)
        scroll.verticalScrollBar().setValue(0)
        for control in (spin, QDoubleSpinBox(view)):
            with self.subTest(control=type(control).__name__):
                control.show()
                control.setValue(5)
                control.setFocus(Qt.FocusReason.TabFocusReason)
                self.wheel(control, 120)
                self.assertEqual(control.value(), 5)
                editor = control.findChild(QLineEdit)
                QTest.mouseClick(editor, Qt.MouseButton.LeftButton)
                self.assertTrue(control.hasFocus())
                self.wheel(control, 120)
                self.assertEqual(control.value(), 6)


if __name__ == "__main__":
    unittest.main()
