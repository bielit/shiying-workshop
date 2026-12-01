from datetime import datetime
from pathlib import Path

from PySide6.QtWidgets import (QApplication, QButtonGroup, QComboBox, QHBoxLayout, QLineEdit,
                               QScrollArea, QVBoxLayout, QWidget)
from shared.engine.download import file_extension

from .common import (button, card, duration, label, message, open_directory, open_path,
                     open_with_default, page, pick_open_program, size)

KINDS = {"video": "视频", "audio": "音频", "animation": "动图", "cover": "封面"}


class Library(QWidget):
    def __init__(self, controller, reconvert, redownload):
        super().__init__()
        self.ctrl, self.reconvert, self.redownload = controller, reconvert, redownload
        self.category, self.rendered = "media", None
        pane, layout = page("成品库", "查找已保存的影音成品和下载文件。")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(pane)
        tabs = QHBoxLayout()
        self.sections = QButtonGroup(self)
        for key, title in (("media", "影音成品"), ("file", "通用文件下载")):
            tab = button(title, lambda _, k=key: self.switch_category(k), "preset")
            tab.setCheckable(True)
            tab.setChecked(key == self.category)
            self.sections.addButton(tab)
            tabs.addWidget(tab)
        tabs.addStretch()
        tabs.addWidget(button("打开文件目录", self.open_default_directory, "soft"))
        layout.addLayout(tabs)
        filters = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("按文件名搜索")
        self.search.setAccessibleName("按文件名搜索")
        self.kind = QComboBox()
        self.kind.setAccessibleName("按类型或后缀筛选")
        filters.addWidget(self.search, 1)
        filters.addWidget(self.kind)
        layout.addLayout(filters)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        panel = QWidget()
        self.results = QVBoxLayout(panel)
        self.results.setContentsMargins(0, 2, 4, 2)
        scroll.setWidget(panel)
        layout.addWidget(scroll, 1)
        self.search.textChanged.connect(self.refresh)
        self.kind.currentIndexChanged.connect(self.refresh)
        controller.changed.connect(self.refresh)
        self.refresh()

    def switch_category(self, category):
        self.category = category
        self.kind.setCurrentIndex(0)
        self.refresh()

    def open_default_directory(self):
        settings = self.ctrl.settings
        path = settings.default_file_directory() if self.category == "file" else settings.get("destination")
        open_directory(self, path)

    def refresh(self):
        assets = self.ctrl.repo.assets(self.category)
        files_view = self.category == "file"
        extensions = sorted({file_extension(row["name"]) for row in assets})
        options = [(None, "全部后缀" if files_view else "全部类型")]
        options += ([(ext, "." + ext if ext else "无后缀") for ext in extensions]
                    if files_view else list(KINDS.items()))
        kind = self.kind.currentData()
        if options != [(self.kind.itemData(i), self.kind.itemText(i)) for i in range(self.kind.count())]:
            self.kind.blockSignals(True)
            self.kind.clear()
            for key, title in options:
                self.kind.addItem(title, key)
            self.kind.setCurrentIndex(max(0, self.kind.findData(kind)))
            self.kind.blockSignals(False)
            kind = self.kind.currentData()
        term = self.search.text().strip().casefold()
        rows = [row for row in assets if (kind is None or
                (file_extension(row["name"]) if files_view else row["kind"]) == kind)
                and term in row["name"].casefold()]
        signature = (self.category, [(r["id"], r["status"]) for r in rows])
        if signature == self.rendered:
            return
        self.rendered = signature
        while self.results.count():
            item = self.results.takeAt(0)
            if item.widget():
                widget = item.widget()
                widget.hide()
                widget.deleteLater()
        if not rows:
            note = "没有找到下载文件。可在首页粘贴直链开始下载。" if files_view else "没有找到影音成品。"
            self.results.addWidget(label(note, "muted", True))
        for row in rows:
            pane, body = card()
            body.addWidget(label(row["name"], "sectionTitle", True))
            path = row["path"]
            if files_view:
                ext = file_extension(row["name"])
                stamp = datetime.fromisoformat(row["created"]).astimezone().strftime("%Y-%m-%d %H:%M")
                details = ["." + ext if ext else "无后缀", size(row["size"]), stamp]
            else:
                details = [KINDS.get(row["kind"], row["kind"]), size(row["size"])]
                if row["duration"] is not None:
                    details.append(duration(row["duration"]))
            if row["status"] == "missing":
                details.append("文件已移动或无法读取")
            body.addWidget(label("  ·  ".join(details), "muted"))
            actions = QHBoxLayout()
            category = row["kind"] if not files_view and row["kind"] in ("video", "audio") else "file"
            settings = self.ctrl.settings
            actions.addWidget(button("打开", lambda _, p=path, c=category: open_with_default(self, p, c, settings)))
            actions.addWidget(button("打开方式", lambda _, p=path, c=category: pick_open_program(
                self, p, c, settings, self.ctrl.changed.emit)))
            actions.addWidget(button("打开所在目录", lambda _, p=path: open_path(self, p, select=True), "soft"))
            if files_view:
                link = self.link(row["id"])
                body.addWidget(label(str(Path(path).parent), "muted", True))
                body.addWidget(label(link or "原链接无法读取", "muted", True))
                history = QHBoxLayout()
                copy = button("复制原链接", lambda _, url=link: QApplication.clipboard().setText(url))
                retry = button("重新下载", lambda _, url=link: self.redownload(url), "soft")
                for item in (copy, retry):
                    item.setEnabled(bool(link))
                    history.addWidget(item)
                history.addWidget(button("移除记录", lambda _, asset=row["id"]: self.remove(asset)))
                history.addStretch()
            elif row["kind"] != "cover":
                actions.addWidget(button("再转成其他格式", lambda _, p=path: self.reconvert(p), "soft"))
            actions.addStretch()
            body.addLayout(actions)
            if files_view:
                body.addLayout(history)
            self.results.addWidget(pane)
        self.results.addStretch()

    def link(self, asset):
        try:
            return self.ctrl.repo.asset_link(asset)
        except (OSError, ValueError):
            return ""

    def remove(self, asset):
        try:
            self.ctrl.repo.remove_file_history(asset)
        except Exception:
            message(self, "记录未移除", "请检查本机任务库是否可写。")
            return
        self.ctrl.changed.emit()
