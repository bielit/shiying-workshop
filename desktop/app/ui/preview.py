from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

from PySide6.QtCore import Qt
from PySide6.QtGui import QImageReader, QPixmap
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit, QScrollArea, QSpinBox, QVBoxLayout, QWidget)
from shared.engine.contracts import PRESETS, SPEC
from shared.engine.errors import MediaError

from .common import button, card, duration, files, label, message, page, show_diagnostic, size

FORMATS = {
    "mp4_hd": ("通用高清", "画面和声音符合要求时直接保存，更省时间"),
    "mp4_chat": ("聊天瘦身", "重新压缩画面，适合发到聊天里"),
    "audio_mp3": ("通用音频", "只保留声音，大多数播放器都能打开"),
    "audio_m4a": ("清晰音频", "只保留声音，符合要求时快速保存"),
    "gif_clip": ("循环动图", "默认取开头五秒，不保留声音"),
    "source_copy": ("原画无损", "保持原画和音质，快速保存"),
}
FIELDS = {
    "maxWidth": "最大宽度（像素）", "maxHeight": "最大高度（像素）", "videoKbps": "视频码率（千比特每秒）",
    "fps": "每秒帧数", "startMs": "开始时间（毫秒）", "endMs": "结束时间（毫秒）", "gifWidth": "动图宽度（像素）",
}
MEDIA_FILTER = "视频和音频 (*.mp4 *.m4v *.mkv *.mov *.webm *.avi *.gif *.ts *.mp3 *.m4a *.aac *.wav *.flac);;所有文件 (*)"


class DropArea(QWidget):
    def __init__(self, action, browse):
        super().__init__()
        self.setObjectName("dropArea")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setAcceptDrops(True)
        self.action = action
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)
        text = label("拖入本地视频批量转格式", "sectionTitle")
        text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(text)
        layout.addWidget(button("添加本地视频", browse), 0, Qt.AlignmentFlag.AlignHCenter)

    def dragEnterEvent(self, event):
        if any(url.isLocalFile() for url in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event):
        self.action([url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()])
        event.acceptProposedAction()


class Preview(QWidget):
    def __init__(self, controller):
        super().__init__()
        self.ctrl = controller
        self.rows = []
        self.serial = 0
        pane, layout = page("首页抓取", "粘贴网页链接，或添加电脑里的文件。选好画质和格式就能保存。")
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
        self.input.setAccessibleName("网页或文件链接")
        self.input.textChanged.connect(self.suggest_file)
        self.input.setFixedHeight(67)
        entry.addWidget(self.input)
        row = QHBoxLayout()
        self.notice = label("", "muted", True)
        row.addWidget(self.notice, 1)
        self.debug = None
        self.diagnostic_button = button("查看排查详情", lambda: show_diagnostic(self, self.debug))
        self.diagnostic_button.hide()
        row.addWidget(self.diagnostic_button)
        row.addWidget(button("解析网页视频", self.parse, "primary"))
        row.addWidget(button("多线程直链下载", self.probe_file, "soft"))
        entry.addLayout(row)
        layout.addWidget(links)
        self.file_source = self.file_info = None
        self.file_card, file_box = card()
        self.file_name = label("", "sectionTitle", True)
        self.file_meta = label("", "muted", True)
        self.file_target = label("", "muted", True)
        for widget in (self.file_name, self.file_meta, self.file_target):
            file_box.addWidget(widget)
        file_choices = QHBoxLayout()
        self.file_paths = QComboBox()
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
        row.addWidget(button("开始多线程下载", self.start_file, "primary"))
        row.addWidget(button("关闭", self.close_file))
        row.addStretch()
        file_box.addLayout(row)
        layout.addWidget(self.file_card)
        self.file_card.hide()
        controller.file_preview.connect(self.show_file)
        controller.file_error.connect(self.file_error)
        controller.changed.connect(self.refresh_file_paths)
        layout.addWidget(DropArea(self.local, self.browse))

        self.history_rows = None
        history, history_form = card()
        history_header = QHBoxLayout()
        history_header.addWidget(label("最近解析（最多保留 20 条）", "sectionTitle"), 1)
        self.clear_history = button("清空历史", self.clear_parses)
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
            button("重新解析", lambda: self.history_action("parse")),
            button("复制原链接", lambda: self.history_action("copy")),
            button("移除", lambda: self.history_action("remove")),
        ]
        for action in self.history_actions:
            actions.addWidget(action)
        actions.addStretch()
        history_form.addLayout(actions)
        layout.addWidget(history)
        self.ctrl.changed.connect(self.refresh_history)
        self.refresh_history()

        self.preview_layout = QVBoxLayout()
        self.empty = label("还没有可选的作品。解析完成后会在这里显示预览。", "muted", True)
        self.preview_layout.addWidget(self.empty)
        layout.addLayout(self.preview_layout)

        options, form = card()
        form.addWidget(label("转格式预设", "sectionTitle"))
        grid = QGridLayout()
        self.preset = "mp4_hd"
        self.presets = {}
        for index, (key, (caption, hint)) in enumerate(FORMATS.items()):
            pick = button(caption, lambda checked, k=key: self.set_preset(k), "preset")
            pick.setCheckable(True)
            pick.setToolTip(hint)
            self.presets[key] = pick
            grid.addWidget(pick, index // 3, index % 3)
        form.addLayout(grid)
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
        layout.addStretch()

        bar = QWidget()
        bar.setObjectName("footer")
        footer = QHBoxLayout(bar)
        footer.setContentsMargins(28, 10, 28, 10)
        self.selected = label("已选 0 项", "muted")
        footer.addWidget(self.selected, 1)
        self.submit_button = button("下载并保存", self.submit, "primary")
        footer.addWidget(self.submit_button)
        outer.addWidget(bar)
        self.set_preset(self.preset)
        self.update_selection()
        self.ctrl.preview.connect(self.add_preview)
        self.ctrl.preview_error.connect(self.show_preview_error)
        last_error = self.ctrl.repo.latest_preview_error()
        if last_error.get("errorMessage"):
            self.show_preview_error(last_error["errorMessage"], last_error.get("debug"))

    def suggest_file(self):
        text = self.input.toPlainText().strip()
        try:
            url = urlsplit(text)
        except ValueError:
            return
        suffix = Path(unquote(url.path)).suffix.lower()
        known = any(suffix.lstrip(".") in row["extensions"] for row in self.ctrl.settings.get("suffixRules"))
        if url.scheme in ("https", "http") and url.hostname and known and not any(c.isspace() for c in text):
            self.show_preview_error("看起来是文件直链，可以使用「多线程直链下载」。", None)

    def close_file(self):
        self.file_source = self.file_info = None
        self.file_card.hide()

    def probe_file(self, _checked=False):
        text = self.input.toPlainText().strip() or QApplication.clipboard().text().strip()
        self.open_file_link(text)

    def open_file_link(self, url):
        self.close_file()
        self.input.setPlainText(url)
        try:
            self.file_source = self.ctrl.probe_file(url)
            self.show_preview_error("正在检查直链文件……", None)
        except (MediaError, ValueError):
            self.show_preview_error("请粘贴一条完整的 HTTP 或 HTTPS 直链。", None)
        except OSError:
            self.show_preview_error("无法保存探测任务，请检查磁盘。", None)

    def file_error(self, source, text):
        if source == self.file_source:
            self.show_preview_error(text, None)

    def show_file(self, source, info):
        if source != self.file_source:
            return
        self.file_info = info
        self.file_name.setText(info["filename"])
        self.file_threads.setValue(self.ctrl.settings.get("downloadThreads"))
        self.file_threads.setEnabled(info["supportsMultiThread"])
        self.refresh_file_paths()
        self.file_card.show()
        self.show_preview_error("", None)

    def refresh_file_paths(self):
        if not self.file_info:
            return
        paths = self.ctrl.settings.get("savedPaths")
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
            rule, folder = self.ctrl.settings.file_destination(info["filename"], self.file_paths.currentData())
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

    def browse(self):
        values = files(self, "添加本地媒体", MEDIA_FILTER)
        if values:
            self.local(values)

    def local(self, paths):
        try:
            self.ctrl.local(paths)
            self.show_preview_error("已加入探测队列。可在任务队列查看进展。", None)
        except Exception:
            message(self, "无法添加文件", "请添加电脑上能够打开的媒体文件。")

    def parse(self):
        text = self.input.toPlainText().strip()
        if not text:
            text = QApplication.clipboard().text().strip()
        try:
            self.ctrl.urls(text)
            self.input.clear()
            self.show_preview_error("已加入解析队列。可在任务队列查看进展。", None)
        except (MediaError, ValueError):
            self.show_preview_error("没有找到有效链接，请粘贴网页或媒体的链接。", None)
        except Exception:
            self.show_preview_error("无法保存任务，请检查本机磁盘空间。", None)

    def set_preset(self, preset):
        self.preset = preset
        for key, pick in self.presets.items():
            pick.setChecked(key == preset)
        self.hint.setText(FORMATS[preset][1])
        allowed = PRESETS[preset]["advanced"]
        for key, widgets in self.fields.items():
            for widget in widgets:
                widget.setVisible(key in allowed)

    def toggle(self):
        expanded = self.advanced_toggle.isChecked()
        self.advanced_panel.setVisible(expanded)
        self.advanced_toggle.setText("收起高级参数" if expanded else "展开高级参数")

    def refresh_history(self):
        records = self.ctrl.repo.recent_parses()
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
        if action == "remove":
            self.ctrl.remove_parse(source)
            return
        record = self.ctrl.repo.parsed_source(source)
        if not record:
            return
        try:
            url = self.ctrl.repo.reference(record)
            if action == "copy":
                QApplication.clipboard().setText(url)
                self.show_preview_error("已复制原链接。", None)
            else:
                self.ctrl.urls(url)
                self.show_preview_error("已加入重新解析队列。", None)
        except (ValueError, OSError):
            message(self, "无法打开原链接", "请重新粘贴网页链接后解析。")

    def clear_parses(self):
        if QMessageBox.question(self, "清空历史解析", "清空最近的解析记录？",
                                defaultButton=QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            self.ctrl.remove_parse()

    def add_preview(self, source, kind, origin, items):
        for row in tuple(self.rows):
            if row[0] == source:
                self.rows.remove(row)
                self.preview_layout.removeWidget(row[-1])
                row[-1].deleteLater()
        self.empty.hide()
        if self.debug is None:
            self.notice.setText("已准备好预览，请选择要保存的作品。")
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
            cover.setText("预览图")
            cover_available = False
            if item.get("localCover"):
                reader = QImageReader(item["localCover"])
                dimensions = reader.size()
                if 0 < dimensions.width() <= 4096 and 0 < dimensions.height() <= 4096:
                    reader.setScaledSize(dimensions.scaled(248, 144, Qt.AspectRatioMode.KeepAspectRatio))
                    image = reader.read()
                    if not image.isNull():
                        image.setDevicePixelRatio(2.)
                        cover.setPixmap(QPixmap.fromImage(image))
                        cover_available = True
            line.addWidget(cover)
            meta = QVBoxLayout()
            line.addLayout(meta, 1)
            title = label(item["title"][:240], "sectionTitle", True)
            meta.addWidget(title)
            details = " · ".join(part for part in (origin if origin == "推特链接" else "",
                                                   duration(item["durationMs"]), item["label"]) if part)
            meta.addWidget(label(details, "muted", True))
            selected = QCheckBox("选中")
            selected.setChecked(item.get("selected", True))
            selected.toggled.connect(self.update_selection)
            line.addWidget(selected)

            choices = QHBoxLayout()
            content.addLayout(choices)
            quality, audio = QComboBox(), QComboBox()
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
        self.submit_button.setText("开始转格式" if selected and all(r[1] == "local" for r in selected) else "下载并保存")
        self.submit_button.setEnabled(bool(selected))

    def submit(self):
        selected = [row for row in self.rows if row[3] and row[3].isChecked()]
        advanced = {}
        try:
            for key, (_, edit) in self.fields.items():
                text = edit.text().strip()
                if text and key in PRESETS[self.preset]["advanced"]:
                    advanced[key] = int(text)
            self.ctrl.add_outputs([(s, k, i, v.currentData(), a.currentData(), c.isChecked())
                                   for s, k, i, _, v, a, c, _ in selected], self.preset, advanced)
        except (ValueError, MediaError):
            message(self, "请检查高级参数", "请输入有效的整数，结束时间须晚于开始时间。")
            return
        except Exception:
            message(self, "无法加入队列", "请检查本机磁盘空间后再试。")
            return
        for row in selected:
            self.rows.remove(row)
            row[-1].deleteLater()
        self.show_preview_error(f"已加入 {len(selected)} 项，可在任务队列查看进展。", None)
        self.update_selection()
