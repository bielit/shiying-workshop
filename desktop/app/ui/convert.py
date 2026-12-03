import os
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QFileDialog, QGridLayout, QHBoxLayout, QLineEdit,
                               QScrollArea, QVBoxLayout, QWidget)
from shared.engine.contracts import PRESETS
from shared.engine.errors import MediaError
from shared.engine.presets import original_extension, source_copy_format

from .common import ComboBox, badge, button, card, duration, files, install_wheel_guard, label, page, size, style_property
from .format_options import FIELDS, advanced_values, codec_name
from .icons import IconLabel
from .media_tools import guide_media, media_state


FORMATS = {
    "mp4_hd": "通用高清 MP4 (.mp4)",
    "mp4_chat": "社交畅发瘦身 MP4 (.mp4)",
    "audio_mp3": "高音质 MP3 (.mp3)",
    "audio_m4a": "M4A 音频 (.m4a)",
    "gif_clip": "调色板 GIF 动图 (.gif)",
    "source_copy": "无损重封装原画",
}
AUDIO_FORMATS = ("audio_mp3", "audio_m4a", "source_copy")
MEDIA_FILTER = ("视频和音频 (*.mp4 *.m4v *.mkv *.mov *.webm *.avi *.gif *.ts *.mp3 *.m4a "
                "*.aac *.wav *.flac *.ogg *.opus);;所有文件 (*.*)")


class DropArea(QWidget):
    def __init__(self, action, browse):
        super().__init__()
        self.setObjectName("dropArea")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setAcceptDrops(True)
        self.action = action
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(7)
        center = Qt.AlignmentFlag.AlignHCenter
        layout.addWidget(IconLabel("upload"), 0, center)
        layout.addWidget(label("拖入一个或多个本地文件", "sectionTitle"), 0, center)
        layout.addWidget(label("自动识别视频和音频，可为每份文件选择输出格式。", "muted", True), 0, center)
        layout.addWidget(button("添加文件", browse, "soft", icon="file-add"), 0, center)

    def dragEnterEvent(self, event):
        if any(url.isLocalFile() for url in event.mimeData().urls()):
            style_property(self, "dragActive", True)
            event.acceptProposedAction()

    def dragLeaveEvent(self, event):
        style_property(self, "dragActive", False)
        event.accept()

    def dropEvent(self, event):
        style_property(self, "dragActive", False)
        paths = [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]
        if paths:
            event.acceptProposedAction()
            self.action(paths)


class FileRow:
    def __init__(self, source, path, view):
        self.source = source
        self.path = Path(path)
        self.details = None
        self.pane, body = card()
        top = QHBoxLayout()
        title = label(self.path.name or str(self.path), "sectionTitle", True)
        title.setToolTip(str(self.path))
        top.addWidget(title, 1)
        self.extension = badge(self.path.suffix.lower() or "无后缀", "neutral")
        self.media = badge("检查中")
        top.addWidget(self.extension)
        top.addWidget(self.media)
        self.selected = QCheckBox("选中")
        self.selected.setEnabled(False)
        top.addWidget(self.selected)
        top.addWidget(button("移除", lambda: view.remove(self), icon="trash"))
        body.addLayout(top)
        self.summary = label("正在检查文件……", "muted", True)
        body.addWidget(self.summary)
        self.warning = label("", "warning", True)
        self.warning.hide()
        body.addWidget(self.warning)
        controls = QHBoxLayout()
        controls.addWidget(label("目标格式"))
        self.target = ComboBox()
        self.target.setAccessibleName("目标格式")
        self.target.setEnabled(False)
        controls.addWidget(self.target)
        controls.addStretch()
        body.addLayout(controls)
        self.selected.toggled.connect(view.update_selection)
        self.target.currentIndexChanged.connect(view.update_selection)

    def update(self, info):
        if info == self.details:
            return
        previously_ready = self.details is not None and not self.details.get("reason")
        self.details = info
        suffix = info.get("ext") or self.path.suffix.lower() or "无后缀"
        self.extension.setText(suffix)
        if info.get("reason"):
            self.media.setText("不支持转换")
            style_property(self.media, "tone", "danger")
            self.summary.setText(f"原后缀 {suffix}" + (f' · {size(info["sizeBytes"])}' if "sizeBytes" in info else ""))
            self.warning.setText(f'不支持转换 · {info["reason"]}')
            self.warning.show()
            self.selected.setChecked(False)
            self.selected.setEnabled(False)
            self.target.setEnabled(False)
            return

        video, audio = info["video"], info["audio"]
        container = original_extension(info["container"], suffix.lstrip("."), video=bool(video),
                                       audio_codec=audio["codec"] if audio else "")
        media = "视频" if video else "纯音频"
        self.media.setText(media)
        style_property(self.media, "tone", "info" if video else "success")
        details = [f"{media} · 原后缀 {suffix}", f'封装 {container.upper() or info["container"] or "未知"}',
                   duration(info["durationMs"] or None), size(info["sizeBytes"])]
        if video:
            details.extend((f'{video["width"]} × {video["height"]}', codec_name(video["codec"])))
            if video["fps"]:
                details.append(f'{video["fps"]:.3g} 帧/秒')
        if audio:
            details.append(codec_name(audio["codec"]))
            if audio["channels"]:
                details.append(f'{audio["channels"]} 声道')
        elif video:
            details.append("无音轨")
        self.summary.setText(" · ".join(details))
        self.warning.hide()
        previous = self.target.currentData()
        self.target.blockSignals(True)
        self.target.clear()
        for key in FORMATS if video else AUDIO_FORMATS:
            text = FORMATS[key]
            if key == "source_copy":
                ext, _ = source_copy_format(container, video["codec"] if video else "",
                                            audio["codec"] if audio else "")
                text = f'{"无损重封装原画" if video else "无损重封装"} (.{ext})'
            self.target.addItem(text, key)
            if key in ("audio_mp3", "audio_m4a") and not audio:
                option = self.target.model().item(self.target.count() - 1)
                option.setEnabled(False)
                option.setToolTip("此文件没有音轨")
        self.target.setCurrentIndex(max(0, self.target.findData(previous)))
        self.target.blockSignals(False)
        self.target.setEnabled(True)
        self.selected.setEnabled(True)
        if not previously_ready:
            self.selected.setChecked(True)


class ConvertView(QWidget):
    def __init__(self, controller):
        super().__init__()
        install_wheel_guard()
        self.ctrl = controller
        self.rows = {}
        self.destination_override = None
        self.adding = False
        self.submitting = False
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        pane, layout = page("格式转换", "添加本地文件，检查原格式并选择要保存的格式。")
        outer.addWidget(pane, 1)

        self.media_hint, hint = card()
        notice = QHBoxLayout()
        notice.addWidget(label("安装音视频扩展包后即可检查和转换本地文件。", "muted", True), 1)
        notice.addWidget(button("一键安装音视频扩展包", lambda: guide_media(self, self.ctrl), "soft"))
        hint.addLayout(notice)
        layout.addWidget(self.media_hint)

        self.drop_area = DropArea(self.add_paths, self.browse)
        layout.addWidget(self.drop_area)
        tools = QHBoxLayout()
        self.batch = ComboBox()
        self.batch.setAccessibleName("全部可转视频统一设为")
        self.batch.addItem("全部可转视频统一设为…")
        for key, title in FORMATS.items():
            self.batch.addItem(title, key)
        self.batch.activated.connect(self.set_video_preset)
        tools.addWidget(self.batch)
        tools.addStretch()
        self.clear_unsupported = button("清空不支持项", self.remove_unsupported)
        tools.addWidget(self.clear_unsupported)
        layout.addLayout(tools)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        results = QWidget()
        self.results = QVBoxLayout(results)
        self.results.setContentsMargins(0, 0, 4, 0)
        self.results.setSpacing(12)
        self.results.addStretch()
        scroll.setWidget(results)
        layout.addWidget(scroll, 1)

        options, form = card()
        folder = QHBoxLayout()
        self.destination = label("", "muted", True)
        folder.addWidget(self.destination, 1)
        folder.addWidget(button("选择输出文件夹", self.choose_destination, icon="folder-open"))
        self.reset_folder = button("使用默认目录", self.reset_destination)
        folder.addWidget(self.reset_folder)
        form.addLayout(folder)
        self.advanced_toggle = button("展开高级参数", self.toggle_advanced)
        self.advanced_toggle.setCheckable(True)
        form.addWidget(self.advanced_toggle, 0, Qt.AlignmentFlag.AlignLeft)
        self.advanced_panel = QWidget()
        grid = QGridLayout(self.advanced_panel)
        grid.setContentsMargins(0, 0, 0, 0)
        self.fields = {}
        for index, (key, name) in enumerate(FIELDS.items()):
            title, editor = label(name), QLineEdit()
            editor.setAccessibleName(name)
            editor.setPlaceholderText("自动")
            title.setBuddy(editor)
            self.fields[key] = title, editor
            grid.addWidget(title, index // 2, index % 2 * 2)
            grid.addWidget(editor, index // 2, index % 2 * 2 + 1)
        form.addWidget(self.advanced_panel)
        self.advanced_panel.hide()
        layout.addWidget(options)
        self.feedback = label("", "status", True)
        self.feedback.hide()
        layout.addWidget(self.feedback)

        footer = QWidget()
        footer.setObjectName("footer")
        bar = QHBoxLayout(footer)
        bar.setContentsMargins(24, 10, 24, 10)
        self.count = label("", "muted")
        bar.addWidget(self.count, 1)
        self.start = button("开始转换", self.submit, "primary", icon="convert")
        bar.addWidget(self.start)
        outer.addWidget(footer)
        controller.changed.connect(self.refresh)
        self.refresh()

    def browse(self):
        self.add_paths(files(self, "添加文件", MEDIA_FILTER))

    def add_paths(self, paths):
        if self.adding:
            return
        additions = {}
        for path in paths:
            absolute = os.path.abspath(path)
            key = os.path.normcase(absolute)
            if key not in self.rows:
                additions.setdefault(key, absolute)
        if not additions:
            return
        if not media_state(self.ctrl)["ready"]:
            guide_media(self, self.ctrl, lambda: self.add_paths(list(additions.values())))
            return
        self.adding = True
        try:
            sources = self.ctrl.local(list(additions.values()))
            if sources is None:
                self.show_feedback("后台引擎仍是旧版本，请退出并停止后台引擎，再重新打开拾影工坊。")
                return
        except MediaError as exc:
            if exc.code == "MEDIA_TOOLS_MISSING":
                guide_media(self, self.ctrl, lambda: self.add_paths(list(additions.values())))
            else:
                self.show_feedback(str(exc))
            return
        except (OSError, ValueError):
            self.show_feedback("文件未加入探测队列，请检查后台引擎。")
            return
        finally:
            self.adding = False
        self.show_feedback("")
        for (key, path), source in zip(additions.items(), sources, strict=True):
            row = self.rows[key] = FileRow(source, path, self)
            self.results.insertWidget(self.results.count() - 1, row.pane)
        self.refresh()

    def refresh(self):
        self.media_hint.setVisible(not media_state(self.ctrl)["ready"])
        probes = {job["source"]: job for job in self.ctrl.jobs() if job["operation"] == "probe_local"}
        for row in self.rows.values():
            job = probes.get(row.source)
            if job is None:
                row.update({"reason": "探测记录已清理，请移除此项并重新添加文件。"})
            elif job["state"] == "completed":
                row.update(job["details"].get("localProbe") or {"reason": "探测结果缺失，请重新添加文件。"})
            elif job["state"] in ("cancelled", "failed"):
                row.update({"reason": job["details"].get("errorMessage") or "探测未完成，请重新添加文件。"})
        self.refresh_destination()
        self.update_selection()

    def remove(self, row):
        self.rows.pop(os.path.normcase(str(row.path)))
        self.results.removeWidget(row.pane)
        row.pane.deleteLater()
        self.update_selection()

    def remove_unsupported(self):
        for row in list(self.rows.values()):
            if row.details and row.details.get("reason"):
                self.remove(row)

    def set_video_preset(self, index):
        preset = self.batch.itemData(index)
        if preset:
            for row in self.rows.values():
                if row.details and row.details.get("video"):
                    target = row.target.findData(preset)
                    if target >= 0 and row.target.model().item(target).isEnabled():
                        row.target.setCurrentIndex(target)
        self.batch.setCurrentIndex(0)

    def refresh_destination(self):
        folder = self.destination_override or self.ctrl.preferences.get("destination")
        self.destination.setText(f"输出文件夹 {folder}")
        self.reset_folder.setVisible(self.destination_override is not None)

    def choose_destination(self):
        current = self.destination_override or self.ctrl.preferences.get("destination")
        folder = QFileDialog.getExistingDirectory(self, "选择输出文件夹", current)
        if folder:
            self.destination_override = folder
            self.refresh_destination()

    def reset_destination(self):
        self.destination_override = None
        self.refresh_destination()

    def toggle_advanced(self):
        expanded = self.advanced_toggle.isChecked()
        self.advanced_panel.setVisible(expanded)
        self.advanced_toggle.setText("收起高级参数" if expanded else "展开高级参数")

    def update_selection(self, *_):
        selected = [row for row in self.rows.values() if row.selected.isChecked()]
        unsupported = sum(bool(row.details and row.details.get("reason")) for row in self.rows.values())
        pending = sum(row.details is None for row in self.rows.values())
        text = f"共 {len(self.rows)} 个文件：已选 {len(selected)} 个可转换，{unsupported} 个不支持转换"
        self.count.setText(text + (f"，{pending} 个待探测" if pending else ""))
        self.start.setEnabled(bool(selected) and not self.submitting)
        self.clear_unsupported.setEnabled(bool(unsupported))
        self.batch.setEnabled(any(row.details and row.details.get("video") for row in self.rows.values()))
        allowed = {key for row in selected for key in PRESETS[row.target.currentData()]["advanced"]}
        self.advanced_toggle.setEnabled(bool(allowed))
        self.advanced_panel.setVisible(bool(allowed) and self.advanced_toggle.isChecked())
        for key, widgets in self.fields.items():
            for widget in widgets:
                widget.setVisible(key in allowed)

    def show_feedback(self, text):
        self.feedback.setText(text)
        self.feedback.setVisible(bool(text))

    def submit(self):
        selected = [row for row in self.rows.values() if row.selected.isChecked()]
        if not selected or self.submitting:
            return
        self.submitting = True
        self.update_selection()
        try:
            tasks = [(row.source, preset, advanced_values(self.fields, preset)) for row in selected
                     if (preset := row.target.currentData())]
            self.ctrl.convert_local(tasks, self.destination_override)
        except MediaError as exc:
            if exc.code == "MEDIA_TOOLS_MISSING":
                guide_media(self, self.ctrl, self.submit)
            else:
                self.show_feedback(str(exc))
        except ValueError:
            self.show_feedback("转换任务未加入队列，请检查高级参数或输出文件夹。")
        except OSError:
            self.show_feedback("转换任务未加入队列，请检查后台引擎和输出文件夹。")
        else:
            for row in selected:
                self.remove(row)
            self.show_feedback(f"已加入 {len(selected)} 项，可在「任务队列 → 下载与转换」查看进展。")
        finally:
            self.submitting = False
            self.update_selection()
