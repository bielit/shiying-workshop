from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

from PySide6.QtCore import QEvent, QRectF, Qt
from PySide6.QtGui import QImageReader, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import (QApplication, QCheckBox, QDialog, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit, QScrollArea, QSpinBox, QVBoxLayout, QWidget)
from shared.engine.contracts import PRESETS
from shared.engine.errors import MediaError
from shared.engine.presets import source_copy_format

from .common import (ComboBox, EmptyState, badge, button, card, duration, files, install_wheel_guard, label,
                     message, page, show_diagnostic, size)
from .format_options import FIELDS, advanced_values, codec_name
from .icons import bind
from .media_tools import guide_media
from .torrent_dialogs import COMMAND_ERRORS, guide_torrent, select_torrent_files

FORMATS = {
    "mp4_hd": ("通用高清", "画面和声音符合要求时直接保存，更省时间"),
    "mp4_chat": ("聊天瘦身", "重新压缩画面，适合发到聊天里"),
    "audio_mp3": ("通用音频", "只保留声音，大多数播放器都能打开"),
    "audio_m4a": ("清晰音频", "只保留声音，符合要求时快速保存"),
    "gif_clip": ("循环动图", "默认取开头五秒，不保留声音"),
    "source_copy": ("原画无损", "保持原画和音质，快速保存"),
}


def selected_tracks(item, quality, audio):
    video_id = quality.currentData()
    video = next((track for track in item["qualities"] if track["id"] == video_id), {})
    audio_id = audio.currentData()
    if audio.currentIndex() == 0 and video.get("hasAudio"):
        audio_id = video_id
    track = next((track for track in item["audioTracks"] if track["id"] == audio_id), {})
    return video, track, audio_id


def format_summary(item, quality, audio):
    video, track, audio_id = selected_tracks(item, quality, audio)
    fallback = item.get("sourceExt", "") if quality.currentIndex() == 0 else ""
    extension = video.get("ext") or (track.get("ext") if not video else None) or fallback
    audio_ext = track.get("ext")
    vcodec = video.get("vcodec", "none" if not video and track else "")
    acodec = track.get("acodec") or (video.get("acodec") if quality.currentData() == audio_id else None)
    if video and audio_id is None:
        acodec = video.get("acodec")
    separate = bool(video and audio_id is not None and quality.currentData() != audio_id)
    source = f".{extension}" if extension else "后缀待确认"
    if separate and audio_ext and audio_ext != extension:
        source += f" + .{audio_ext}"
    expected = None
    if vcodec and acodec:
        expected, _ = source_copy_format(extension, "" if vcodec == "none" else vcodec,
                                         "" if acodec == "none" else acodec, separate=separate)
    if expected == "mp4":
        advice = "可保留原文件。如在播放器中遇到兼容问题，可转为通用高清 MP4。"
    elif expected in ("webm", "mkv") and video:
        advice = "如需在聊天软件或旧播放器直接播放，可取消勾选并选择通用高清 MP4。"
    elif expected:
        advice = "可保留当前编码，或按播放设备支持的格式转换。"
    else:
        advice = "来源未提供完整的格式信息，实际后缀将在下载探测后确定。"
    return source, codec_name(vcodec), codec_name(acodec), f".{expected}" if expected else "下载后确认", advice


class Preview(QWidget):
    def __init__(self, controller, locate_torrent=None):
        super().__init__()
        self.locate_torrent = locate_torrent
        self.setAcceptDrops(True)
        install_wheel_guard()
        self.ctrl = controller
        self.rows = []
        self.serial = 0
        pane, layout = page("首页抓取", "粘贴网页链接解析视频，或输入文件直链下载。")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = self.scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(pane)
        outer.addWidget(scroll)

        links, entry = card()
        entry.addWidget(label("网页或文件链接", "sectionTitle"))
        self.input = QPlainTextEdit()
        self.input.setPlaceholderText("在此粘贴一条链接，或每行放一条链接")
        self.input.setAccessibleName("网页、文件或磁力链接")
        self.input.viewport().installEventFilter(self)
        self.input.installEventFilter(self)
        self.input.textChanged.connect(self.suggest_file)
        self.input.setFixedHeight(76)
        entry.addWidget(self.input)
        row = QHBoxLayout()
        self.notice = label("", "muted", True)
        row.addWidget(self.notice, 1)
        self.debug = None
        self.diagnostic_button = button("查看排查详情", lambda: show_diagnostic(self, self.debug))
        self.diagnostic_button.hide()
        row.addWidget(self.diagnostic_button)
        row.addWidget(button("粘贴", self.input.paste, icon="clipboard"))
        self.parse_button = button("解析网页视频", self.parse, "primary", icon="link")
        row.addWidget(self.parse_button)
        self.direct_button = button("多线程直链下载", self.probe_file, "soft", icon="bolt")
        row.addWidget(self.direct_button)
        seed_row = QHBoxLayout()
        seed_row.addWidget(button("选择种子文件", self.choose_torrent, icon="file-add"))
        seed_row.addWidget(label("也可以拖入本地种子文件", "muted"), 1)
        entry.addLayout(row)
        entry.addLayout(seed_row)
        layout.addWidget(links)
        self.file_source = self.file_info = None
        self.file_card, file_box = card()
        self.file_name = label("", "sectionTitle", True)
        self.file_meta = label("", "muted", True)
        self.file_target = label("", "muted", True)
        for widget in (self.file_name, self.file_meta, self.file_target):
            file_box.addWidget(widget)
        file_choices = QHBoxLayout()
        self.file_paths = ComboBox()
        self.file_paths.setAccessibleName("本次保存路径")
        self.file_threads = QSpinBox()
        self.file_threads.setRange(1, 16)
        self.file_threads.setAccessibleName("本次下载线程数")
        file_choices.addWidget(self.file_paths, 1)
        file_choices.addWidget(label("线程数"))
        file_choices.addWidget(self.file_threads)
        file_box.addLayout(file_choices)
        self.file_paths.currentIndexChanged.connect(self.update_file_target)
        self.file_threads.valueChanged.connect(self.update_file_target)
        row = QHBoxLayout()
        row.addWidget(button("开始多线程下载", self.start_file, "primary", icon="bolt"))
        row.addWidget(button("关闭", self.close_file))
        row.addStretch()
        file_box.addLayout(row)
        layout.addWidget(self.file_card)
        self.file_card.hide()
        controller.file_preview.connect(self.show_file)
        controller.restore_file.connect(self.restore_file)
        controller.changed.connect(self.refresh_file_paths)
        self.history_rows = None
        history, history_form = card()
        history_header = QHBoxLayout()
        history_header.addWidget(label("最近解析（最多保留 20 条）", "sectionTitle"), 1)
        self.clear_history = button("清空历史", self.clear_parses, icon="trash")
        history_header.addWidget(self.clear_history)
        history_form.addLayout(history_header)
        self.history_empty = label("解析网页后可从这里继续下载。", "muted")
        history_form.addWidget(self.history_empty)
        self.history = QListWidget()
        self.history.setAccessibleName("最近解析")
        self.history.setSpacing(3)
        self.history.itemClicked.connect(self.open_history_item)
        self.history.itemActivated.connect(self.open_history_item)
        self.history.currentItemChanged.connect(self.history_actions_changed)
        history_form.addWidget(self.history)
        actions = QHBoxLayout()
        self.history_actions = [
            button("重新解析", lambda: self.history_action("parse"), icon="retry"),
            button("复制原链接", lambda: self.history_action("copy"), icon="copy"),
            button("移除", lambda: self.history_action("remove"), icon="trash"),
        ]
        for action in self.history_actions:
            actions.addWidget(action)
        actions.addStretch()
        history_form.addLayout(actions)
        self.ctrl.changed.connect(self.refresh_history)
        self.refresh_history()

        self.preview_layout = QVBoxLayout()
        self.preview_layout.setSpacing(14)
        self.empty = EmptyState("media", "暂无作品预览", "解析完成后，可在这里查看作品并选择要保存的内容。")
        self.preview_layout.addWidget(self.empty)
        layout.addLayout(self.preview_layout)

        options, form = card()
        self.keep_original = QCheckBox("不转格式，保留原文件")
        self.keep_original.setChecked(True)
        self.keep_original.setProperty("role", "sectionTitle")
        format_controls = QHBoxLayout()
        format_controls.addWidget(self.keep_original, 1)
        self.format_button = button("查看后缀与格式详情", self.show_format_details, "soft", icon="external")
        format_controls.addWidget(self.format_button)
        form.addLayout(format_controls)
        self.format_info = badge("")
        self.format_info.setWordWrap(True)
        form.addWidget(self.format_info)
        preset_label = label("转换格式预设")
        form.addWidget(preset_label)
        self.preset_combo = ComboBox()
        self.preset_combo.setAccessibleName("转换格式预设")
        preset_label.setBuddy(self.preset_combo)
        self.preset = "mp4_hd"
        for key, (caption, hint) in FORMATS.items():
            self.preset_combo.addItem(caption, key)
            self.preset_combo.setItemData(self.preset_combo.count() - 1, hint, Qt.ItemDataRole.ToolTipRole)
        form.addWidget(self.preset_combo)
        self.hint = label("", "muted", True)
        form.addWidget(self.hint)
        self.advanced_toggle = button("展开高级参数", self.toggle)
        self.advanced_toggle.setCheckable(True)
        form.addWidget(self.advanced_toggle, 0, Qt.AlignmentFlag.AlignLeft)
        self.advanced_panel = QWidget()
        fields = QGridLayout(self.advanced_panel)
        fields.setContentsMargins(0, 0, 0, 0)
        self.fields = {}
        for index, (key, caption) in enumerate(FIELDS.items()):
            title = label(caption)
            editor = QLineEdit()
            editor.setAccessibleName(caption)
            editor.setPlaceholderText("自动")
            title.setBuddy(editor)
            self.fields[key] = title, editor
            fields.addWidget(title, index // 2, index % 2 * 2)
            fields.addWidget(editor, index // 2, index % 2 * 2 + 1)
        form.addWidget(self.advanced_panel)
        self.advanced_panel.hide()
        layout.addWidget(options)
        layout.addWidget(history)
        layout.addStretch()

        bar = QWidget()
        bar.setObjectName("footer")
        footer = QHBoxLayout(bar)
        footer.setContentsMargins(24, 10, 24, 10)
        self.selected = label("已选 0 项", "muted")
        footer.addWidget(self.selected, 1)
        self.submit_button = button("下载并保存", self.submit, "primary", icon="download")
        footer.addWidget(self.submit_button)
        outer.addWidget(bar)
        self.set_preset(self.preset)
        self.preset_combo.currentIndexChanged.connect(lambda: self.set_preset(self.preset_combo.currentData()))
        self.keep_original.toggled.connect(self.original_changed)
        self.original_changed(self.keep_original.isChecked())
        self.update_selection()
        self.ctrl.preview.connect(self.add_preview)
        self.ctrl.preview_error.connect(self.show_preview_error)
        self.ctrl.preview_cleared.connect(self.clear_preview_error)

    def restore_file(self, kind, data):
        if kind == "file_preview":
            self.file_source = data[0]
            self.show_file(*data)

    @staticmethod
    def is_magnet(text):
        return text.startswith("magnet:?xt=")

    @staticmethod
    def dropped_torrent(event):
        urls = event.mimeData().urls()
        if len(urls) == 1 and urls[0].isLocalFile():
            path = Path(urls[0].toLocalFile())
            if path.suffix.casefold() == ".torrent":
                return path
        return None

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.Drop):
            if self.handle_torrent_drop(event):
                return True
        return super().eventFilter(watched, event)

    def handle_torrent_drop(self, event):
        path = self.dropped_torrent(event)
        if path is None:
            return False
        event.acceptProposedAction()
        if event.type() == QEvent.Type.Drop:
            self.submit_torrent(path, seed_file=True)
        return True

    def dragEnterEvent(self, event):
        if not self.handle_torrent_drop(event):
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if not self.handle_torrent_drop(event):
            super().dragMoveEvent(event)

    def dropEvent(self, event):
        if not self.handle_torrent_drop(event):
            super().dropEvent(event)

    def choose_torrent(self):
        chosen = files(self, "选择种子文件", "种子文件 (*.torrent)")
        if chosen:
            self.submit_torrent(chosen[0], seed_file=True)

    def submit_torrent(self, source, *, seed_file=False):
        if not self.ctrl.torrent_tools().get("ready"):
            guide_torrent(self, self.ctrl, lambda: self.submit_torrent(source, seed_file=seed_file))
            return
        try:
            add = self.ctrl.torrent_add_file if seed_file else self.ctrl.torrent_add_magnet
            row = add(source, reuse_active=True)
        except COMMAND_ERRORS as exc:
            self.show_preview_error(str(exc) or "无法读取磁力链接或种子文件，请换一个试试。", None)
            return
        if row.get("duplicate"):
            message(self, "任务已在队列里", "这条磁力或种子已经添加过，将为你打开队列里的记录。")
            if self.locate_torrent:
                self.locate_torrent(row["id"])
            return
        if not seed_file and self.input.toPlainText().strip() == source:
            self.input.clear()
        select_torrent_files(self, self.ctrl, row["id"])

    def suggest_file(self):
        text = self.input.toPlainText().strip()
        magnet = self.is_magnet(text)
        self.parse_button.setText("解析磁力" if magnet else "解析网页视频")
        self.direct_button.setEnabled(not magnet)
        if magnet:
            self.clear_notice()
            return
        try:
            url = urlsplit(text)
        except ValueError:
            return
        suffix = Path(unquote(url.path)).suffix.lower()
        known = any(suffix.lstrip(".") in row["extensions"] for row in self.ctrl.preferences.get("suffixRules"))
        if url.scheme in ("https", "http") and url.hostname and known and not any(c.isspace() for c in text):
            self.show_preview_error("看起来是文件直链，可以使用「多线程直链下载」。", None)

    def close_file(self):
        self.file_source = self.file_info = None
        self.file_card.hide()

    def probe_file(self, _checked=False):
        text = self.input.toPlainText().strip() or QApplication.clipboard().text().strip()
        self.open_file_link(text)

    def open_file_link(self, url):
        self.clear_notice()
        self.close_file()
        self.input.setPlainText(url)
        self.show_preview_error("正在检查直链文件……", None)
        try:
            self.file_source = self.ctrl.probe_file(url)
            cached = self.ctrl.snapshot["home"]["file"]
            if cached and cached[1][0] == self.file_source:
                self.restore_file(*cached)
        except (MediaError, ValueError):
            self.show_preview_error("请粘贴一条完整的 HTTP 或 HTTPS 直链。", None)
        except OSError:
            self.show_preview_error("无法保存探测任务，请检查磁盘。", None)

    def show_file(self, source, info):
        if source != self.file_source:
            return
        self.clear_notice()
        self.file_info = info
        self.file_name.setText(info["filename"])
        self.file_threads.setValue(self.ctrl.preferences.get("downloadThreads"))
        self.file_threads.setEnabled(info["supportsMultiThread"])
        self.refresh_file_paths()
        self.file_card.show()

    def refresh_file_paths(self):
        if not self.file_info:
            return
        paths = self.ctrl.preferences.get("savedPaths")
        old = self.file_paths.currentData()
        self.file_paths.blockSignals(True)
        self.file_paths.clear()
        self.file_paths.addItem("自动选择保存位置", None)
        for path in paths:
            self.file_paths.addItem(path["name"], path["id"])
        self.file_paths.setCurrentIndex(max(0, self.file_paths.findData(old)))
        self.file_paths.blockSignals(False)
        self.update_file_target()

    def update_file_target(self, *_):
        info = self.file_info
        if info is None:
            return
        mode = (f'支持多线程 · 本次 {self.file_threads.value()} 线程'
                if info["supportsMultiThread"] else "本次使用单线程")
        self.file_meta.setText(f'{size(info["sizeBytes"])}  ·  {mode}')
        try:
            rule, folder = self.ctrl.preferences.file_destination(info["filename"], self.file_paths.currentData())
            prefix = f"自动命中「{rule}」 · " if rule else ""
            self.file_target.setText(prefix + f"预计保存到 {folder}")
        except (ValueError, OSError):
            self.file_target.setText("保存路径无效，请检查设置。")

    def start_file(self):
        if not self.file_info:
            return
        try:
            self.ctrl.download_file(self.file_source, self.file_info["filename"],
                                    self.file_threads.value(), self.file_paths.currentData())
        except (ValueError, OSError):
            self.show_preview_error("任务未加入队列，请检查保存路径。", None)
            return
        self.close_file()
        self.input.clear()
        self.show_preview_error("已加入下载队列。", None)

    def show_preview_error(self, message, debug):
        self.debug = debug
        self.notice.setText(message)
        self.diagnostic_button.setVisible(bool(debug))

    def clear_notice(self):
        self.show_preview_error("", None)

    def clear_preview_error(self):
        if self.debug is not None:
            self.clear_notice()

    def parse(self):
        self.clear_notice()
        text = self.input.toPlainText().strip()
        if not text:
            text = QApplication.clipboard().text().strip()
        if self.is_magnet(text):
            self.submit_torrent(text)
            return
        try:
            self.show_preview_error("已加入解析队列。可在任务队列查看进展。", None)
            self.ctrl.urls(text)
            self.input.clear()
        except (MediaError, ValueError):
            self.show_preview_error("没有找到有效链接，请粘贴网页或媒体的链接。", None)
        except Exception:
            self.show_preview_error("无法保存任务，请检查本机磁盘空间。", None)

    def set_preset(self, preset):
        self.preset = preset
        self.preset_combo.setCurrentIndex(self.preset_combo.findData(preset))
        self.hint.setText(FORMATS["source_copy" if self.keep_original.isChecked() else preset][1])
        allowed = PRESETS[preset]["advanced"]
        for key, widgets in self.fields.items():
            for widget in widgets:
                widget.setVisible(key in allowed)

    def original_changed(self, enabled):
        self.preset_combo.setEnabled(not enabled)
        self.advanced_toggle.setEnabled(not enabled)
        self.advanced_panel.setEnabled(not enabled)
        self.hint.setText(FORMATS["source_copy" if enabled else self.preset][1])

    def toggle(self):
        expanded = self.advanced_toggle.isChecked()
        self.advanced_panel.setVisible(expanded)
        self.advanced_toggle.setText("收起高级参数" if expanded else "展开高级参数")

    def refresh_history(self):
        records = self.ctrl.history()
        if records == self.history_rows:
            return
        self.history_rows = records
        previous = self.history.currentItem()
        source = previous.data(Qt.ItemDataRole.UserRole) if previous else None
        self.history.clear()
        for record in records:
            stamp = datetime.fromisoformat(record["created"]).astimezone().strftime("%m-%d %H:%M")
            title = " ".join(record["title"].split())[:95]
            item = QListWidgetItem(f'{title}   ·   {record["label"]}   ·   {record["item_count"]} 项   ·   {stamp}')
            item.setData(Qt.ItemDataRole.UserRole, record["source"])
            item.setToolTip(title)
            self.history.addItem(item)
            if record["source"] == source:
                self.history.setCurrentItem(item)
        if records:
            row_height = self.history.sizeHintForRow(0) + 2 * self.history.spacing()
            self.history.setFixedHeight(min(152, len(records) * row_height + 4))
        self.history.setVisible(bool(records))
        for action in self.history_actions:
            action.setVisible(bool(records))
        self.history_empty.setVisible(not records)
        self.clear_history.setEnabled(bool(records))
        self.history_actions_changed()

    def history_actions_changed(self, *_):
        for action in self.history_actions:
            action.setEnabled(self.history.currentItem() is not None)

    def open_history_item(self, item):
        source = item.data(Qt.ItemDataRole.UserRole)
        if self.ctrl.reopen_parse(source):
            self.reveal_source(source)

    def reveal_source(self, source):
        first = next((row[-1] for row in self.rows if row[0] == source and row[1] == "url"), None)
        if first:
            self.preview_layout.activate()
            self.scroll.ensureWidgetVisible(first, 0, 14)

    def history_action(self, action):
        item = self.history.currentItem()
        if item is None:
            return
        source = item.data(Qt.ItemDataRole.UserRole)
        try:
            if action == "remove":
                self.ctrl.remove_parse(source)
                return
            url = self.ctrl.command("parse_link", source)
            if not url:
                return
            if action == "copy":
                QApplication.clipboard().setText(url)
                self.show_preview_error("已复制原链接。", None)
            else:
                self.clear_notice()
                self.show_preview_error("已加入重新解析队列。", None)
                self.ctrl.urls(url)
        except (ValueError, OSError):
            message(self, "无法打开原链接", "请重新粘贴网页链接后解析。")

    def clear_parses(self):
        if QMessageBox.question(self, "清空历史解析", "清空最近的解析记录？",
                                defaultButton=QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            try:
                self.ctrl.remove_parse()
            except OSError:
                message(self, "解析记录未清空", "请检查后台引擎连接和本机任务库。")

    def add_preview(self, source, kind, origin, items):
        if kind != "url":
            return
        self.clear_notice()
        for row in tuple(self.rows):
            if row[0] == source:
                self.rows.remove(row)
                self.preview_layout.removeWidget(row[-1])
                row[-1].deleteLater()
        self.empty.hide()
        if origin == "推特链接" and len(items) > 1 and not all(item["selected"] for item in items):
            link = button("选中整条推文的作品", lambda: self.select_source(source))
            self.preview_layout.addWidget(link, 0, Qt.AlignmentFlag.AlignLeft)
            self.rows.append((source, kind, None, None, None, None, None, link))
        for item in items:
            pane, content = card()
            line = QHBoxLayout()
            content.addLayout(line)
            cover = QLabel()
            cover.setObjectName("thumbnail")
            cover.setAlignment(Qt.AlignmentFlag.AlignCenter)
            cover.setFixedSize(124, 72)
            cover.setAccessibleName("预览图")
            cover_available = False
            if item.get("localCover"):
                reader = QImageReader(item["localCover"])
                dimensions = reader.size()
                if 0 < dimensions.width() <= 4096 and 0 < dimensions.height() <= 4096:
                    reader.setScaledSize(dimensions.scaled(248, 144, Qt.AspectRatioMode.KeepAspectRatio))
                    image = reader.read()
                    if not image.isNull():
                        rounded = QPixmap(image.size())
                        rounded.fill(Qt.GlobalColor.transparent)
                        painter = QPainter(rounded)
                        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                        mask = QPainterPath()
                        mask.addRoundedRect(QRectF(image.rect()), 16, 16)
                        painter.setClipPath(mask)
                        painter.drawImage(0, 0, image)
                        painter.end()
                        rounded.setDevicePixelRatio(2.)
                        cover.setPixmap(rounded)
                        cover_available = True
            if not cover_available:
                bind(cover, "media", size=24, tone="accent")
            line.addWidget(cover)
            meta = QVBoxLayout()
            line.addLayout(meta, 1)
            title = label(item["title"][:240], "sectionTitle", True)
            meta.addWidget(title)
            details = " · ".join(part for part in (origin if origin == "推特链接" else "",
                                                   duration(item["durationMs"]), item["label"]) if part)
            meta.addWidget(label(details, "muted", True))
            format_line = badge("", "neutral")
            format_line.setObjectName("sourceFormat")
            meta.addWidget(format_line, 0, Qt.AlignmentFlag.AlignLeft)
            selected = QCheckBox("选中")
            selected.setChecked(item.get("selected", True))
            selected.toggled.connect(self.update_selection)
            line.addWidget(selected)

            choices = QHBoxLayout()
            content.addLayout(choices)
            quality, audio = ComboBox(), ComboBox()
            quality.setAccessibleName("画质")
            audio.setAccessibleName("音轨")
            quality.addItem("可用最高", item.get("defaultVideo"))
            for index, fmt in enumerate(item["qualities"], 1):
                caption = f'{fmt["width"]} × {fmt["height"]}' if fmt["height"] else f"画质 {index}"
                if fmt["fps"]:
                    caption += f' · {fmt["fps"]:g} 帧'
                quality.addItem(caption, fmt["id"])
            quality.setEnabled(bool(item["qualities"]))
            audio.addItem("原始音轨", item.get("defaultAudio"))
            for index, track in enumerate(item["audioTracks"], 1):
                channels = f' · {track["channels"]} 声道' if track["channels"] else ""
                audio.addItem(f"音轨 {index}" + channels, track["id"])
            audio.setEnabled(bool(item["audioTracks"]))
            def refresh_format(_=None, entry=item, v=quality, a=audio, display=format_line):
                suffix, video_codec, audio_codec, _, _ = format_summary(entry, v, a)
                display.setText(f"{suffix} · {video_codec}/{audio_codec}")
                self.update_selection()

            quality.currentIndexChanged.connect(refresh_format)
            audio.currentIndexChanged.connect(refresh_format)
            refresh_format()
            choices.addWidget(label("画质"))
            choices.addWidget(quality)
            choices.addSpacing(6)
            choices.addWidget(label("音轨"))
            choices.addWidget(audio)
            choices.addStretch()
            save_cover = QCheckBox("另存封面")
            save_cover.setEnabled(cover_available)
            choices.addWidget(save_cover)
            self.preview_layout.addWidget(pane)
            self.rows.append((source, kind, item, selected, quality, audio, save_cover, pane))
        self.update_selection()

    def select_source(self, source):
        for row in self.rows:
            if row[0] == source and row[3]:
                row[3].setChecked(True)

    def update_selection(self):
        selected = [row for row in self.rows if row[3] and row[3].isChecked()]
        self.selected.setText(f"已选 {len(selected)} 项")
        self.submit_button.setEnabled(bool(selected))
        self.format_button.setEnabled(bool(selected))
        suffixes = dict.fromkeys(format_summary(row[2], row[4], row[5])[3] for row in selected)
        summary = f'保留原文件预计保存为 {"、".join(suffixes)}' if suffixes else "选中作品即可查看原格式与预计后缀"
        self.format_info.setText(f"格式预览 · {summary}")

    def show_format_details(self):
        dialog = QDialog(self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle("后缀与格式详情")
        dialog.resize(620, 400)
        layout = QVBoxLayout(dialog)
        body = QPlainTextEdit()
        body.setAccessibleName("后缀与格式详情")
        body.setReadOnly(True)
        details = []
        for _, _, item, selected, quality, audio, _, _ in self.rows:
            if selected and selected.isChecked():
                source, vcodec, acodec, expected, advice = format_summary(item, quality, audio)
                details.append(f'{item["title"]}\n原始封装 {source}\n视频 {vcodec} · 音频 {acodec}\n'
                               f'保留原文件预计后缀 {expected}\n{advice}')
        body.setPlainText("\n\n".join(details))
        layout.addWidget(body)
        layout.addWidget(button("关闭", dialog.accept), 0, Qt.AlignmentFlag.AlignRight)
        dialog.open()

    def submit(self):
        selected = [row for row in self.rows if row[3] and row[3].isChecked()]
        if not selected:
            return
        preset = "source_copy" if self.keep_original.isChecked() else self.preset
        try:
            tasks = [(s, k, i, v.currentData(), selected_tracks(i, v, a)[2], c.isChecked())
                     for s, k, i, _, v, a, c, _ in selected]
            advanced = advanced_values(self.fields, preset)
        except (ValueError, MediaError):
            message(self, "请检查高级参数", "请输入有效的整数，结束时间须晚于开始时间。")
            return
        self.save_outputs(selected, tasks, preset, advanced)

    def save_outputs(self, selected, tasks, preset, advanced):
        try:
            self.ctrl.add_outputs(tasks, preset, advanced)
        except MediaError as exc:
            if exc.code == "MEDIA_TOOLS_MISSING":
                guide_media(self, self.ctrl, lambda: self.save_outputs(selected, tasks, preset, advanced))
            else:
                message(self, "无法加入队列", str(exc))
            return
        except ValueError:
            message(self, "请检查高级参数", "请输入有效的整数，结束时间须晚于开始时间。")
            return
        except Exception:
            message(self, "无法加入队列", "请检查本机磁盘空间后再试。")
            return
        for row in selected:
            if row in self.rows:
                self.rows.remove(row)
                row[-1].deleteLater()
        self.show_preview_error(f"已加入 {len(selected)} 项，可在任务队列查看进展。", None)
        self.update_selection()
