from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import (QApplication, QButtonGroup, QFrame, QHBoxLayout, QLayout, QLineEdit,
                               QScrollArea, QVBoxLayout, QWidget)
from shared.engine.download import file_extension

from .common import (ComboBox, EmptyState, add_search_icon, badge, button, card, duration, label, message, open_directory,
                     open_path, open_with_default, page, pick_open_program, size, style_property)

KINDS = {"video": "视频", "audio": "音频", "animation": "动图", "cover": "封面"}
SORTS = (("最新保存", "created", True), ("最早保存", "created", False),
         ("文件从大到小", "size", True), ("文件从小到大", "size", False), ("名称 A→Z", "name", False))


class Library(QWidget):
    def __init__(self, controller, reconvert, redownload):
        super().__init__()
        self.ctrl, self.reconvert, self.redownload = controller, reconvert, redownload
        self.category, self.rendered = "media", None
        self.located = None
        self.cards = {}
        self.locate_timer = QTimer(self, singleShot=True)
        self.locate_timer.timeout.connect(self.scroll_to_located)
        pane, layout = page("成品库", "查找已保存的影音成品和下载文件。")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(pane)
        tabs = QHBoxLayout()
        segments = QFrame()
        segments.setObjectName("segments")
        choices = QHBoxLayout(segments)
        choices.setContentsMargins(3, 3, 3, 3)
        choices.setSpacing(3)
        self.sections = QButtonGroup(self)
        self.section_buttons = {}
        for key, title in (("media", "影音成品"), ("file", "通用文件下载")):
            tab = button(title, lambda _, k=key: self.switch_category(k), "preset")
            tab.setCheckable(True)
            tab.setChecked(key == self.category)
            self.sections.addButton(tab)
            self.section_buttons[key] = tab
            choices.addWidget(tab)
        tabs.addWidget(segments)
        tabs.addStretch()
        tabs.addWidget(button("打开文件目录", self.open_default_directory, "soft", icon="folder-open"))
        layout.addLayout(tabs)
        filters = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("按文件名搜索")
        self.search.setAccessibleName("按文件名搜索")
        self.search.setClearButtonEnabled(True)
        add_search_icon(self.search)
        self.kind = ComboBox()
        self.kind.setAccessibleName("按类型或后缀筛选")
        self.sort = ComboBox()
        self.sort.setAccessibleName("成品排序")
        self.sort.addItems([item[0] for item in SORTS])
        filters.addWidget(self.search, 1)
        filters.addWidget(self.kind)
        filters.addWidget(self.sort)
        layout.addLayout(filters)
        scroll = self.scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        panel = QWidget()
        self.results = QVBoxLayout(panel)
        self.results.setContentsMargins(0, 2, 4, 2)
        self.results.setSpacing(12)
        self.results.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        scroll.setWidget(panel)
        layout.addWidget(scroll, 1)
        self.search.textChanged.connect(self.refresh)
        self.kind.currentIndexChanged.connect(self.refresh)
        self.sort.currentIndexChanged.connect(self.refresh)
        controller.changed.connect(self.refresh)
        self.refresh()

    def switch_category(self, category):
        if category == self.category:
            return
        self.category = category
        self.section_buttons[category].setChecked(True)
        self.kind.setCurrentIndex(0)
        self.refresh()

    def locate(self, category, asset_id):
        asset = next((row for row in self.ctrl.assets(category) if row["id"] == asset_id), None)
        if asset is None:
            return False
        self.switch_category(category)
        if self.search.text().strip().casefold() not in asset["name"].casefold():
            self.search.clear()
        kind = file_extension(asset["name"]) if category == "file" else asset["kind"]
        if self.kind.currentData() not in (None, kind):
            self.kind.setCurrentIndex(0)
        self.refresh()
        if self.located in self.cards:
            self.highlight(self.cards[self.located], False)
        self.located = asset_id
        target = self.cards[asset_id]
        self.highlight(target, True)
        self.locate_timer.start(0)
        return True

    def scroll_to_located(self):
        target = self.cards.get(self.located)
        if target is not None and self.isVisible():
            self.results.activate()
            target.setFocus(Qt.FocusReason.OtherFocusReason)
            self.scroll.ensureWidgetVisible(target, 0, 14)

    @staticmethod
    def highlight(pane, enabled):
        style_property(pane, "located", enabled)
        pane.setAccessibleDescription("来自任务队列的成品" if enabled else "")

    def open_default_directory(self):
        settings = self.ctrl.preferences
        path = settings.default_file_directory() if self.category == "file" else settings.get("destination")
        open_directory(self, path)

    def refresh(self):
        assets = self.ctrl.assets(self.category)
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
        _, field, descending = SORTS[self.sort.currentIndex()]
        sort_keys = {"name": lambda row: row["name"].casefold(),
                     "created": lambda row: datetime.fromisoformat(row["created"]).timestamp(),
                     "size": lambda row: row["size"]}
        rows.sort(key=sort_keys[field], reverse=descending)
        filtered = bool(term) or kind is not None
        signature = (self.category, not rows and filtered, [(r["id"], r["status"]) for r in rows])
        if signature == self.rendered:
            return
        self.rendered = signature
        self.cards.clear()
        while self.results.count():
            item = self.results.takeAt(0)
            if item.widget():
                widget = item.widget()
                widget.hide()
                widget.deleteLater()
        if not rows:
            title = "暂无下载文件" if files_view else "暂无影音成品"
            note = "可在首页粘贴直链开始下载。" if files_view else "下载或转换完成的影音文件会显示在这里。"
            if filtered:
                title, note = "没有匹配的文件", "可换一个关键词或调整筛选条件。"
            self.results.addWidget(EmptyState("folder", title, note))
        for row in rows:
            pane, body = card()
            pane.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
            self.cards[row["id"]] = pane
            if row["id"] == self.located:
                self.highlight(pane, True)
            header = QHBoxLayout()
            header.addWidget(label(row["name"], "sectionTitle", True), 1)
            path = row["path"]
            if files_view:
                ext = file_extension(row["name"])
                stamp = datetime.fromisoformat(row["created"]).astimezone().strftime("%Y-%m-%d %H:%M")
                details = ["." + ext if ext else "无后缀", size(row["size"]), stamp]
                header.addWidget(badge(details[0], "neutral"))
            else:
                details = [KINDS.get(row["kind"], row["kind"]), size(row["size"])]
                header.addWidget(badge(details[0]))
                if row["duration"] is not None:
                    details.append(duration(row["duration"]))
            if row["status"] == "missing":
                details.append("文件已移动或无法读取")
            body.addLayout(header)
            body.addWidget(label("  ·  ".join(details), "measurement", True))
            actions = QHBoxLayout()
            category = row["kind"] if not files_view and row["kind"] in ("video", "audio") else "file"
            settings = self.ctrl.preferences
            actions.addWidget(button("打开", lambda _, p=path, c=category: open_with_default(self, p, c, settings),
                                     "soft", icon="play"))
            actions.addWidget(button("打开方式", lambda _, p=path, c=category: pick_open_program(
                self, p, c, settings), icon="external"))
            actions.addWidget(button("打开所在目录", lambda _, p=path: open_path(self, p, select=True),
                                     icon="folder-open"))
            if files_view:
                body.addWidget(label(str(Path(path).parent), "muted", True))
                history = QHBoxLayout()
                copy = button("复制原链接", lambda _, asset=row["id"]: self.use_link(
                    asset, QApplication.clipboard().setText), icon="copy")
                retry = button("重新下载", lambda _, asset=row["id"]: self.use_link(asset, self.redownload),
                               "soft", icon="retry")
                for item in (copy, retry):
                    history.addWidget(item)
                history.addWidget(button("移除记录", lambda _, asset=row["id"]: self.remove(asset), icon="trash"))
                history.addStretch()
            elif row["kind"] != "cover":
                actions.addWidget(button("再转码", lambda _, p=path: self.reconvert(p), icon="convert"))
            actions.addStretch()
            body.addLayout(actions)
            if files_view:
                body.addLayout(history)
            self.results.addWidget(pane)
        self.results.addStretch()

    def use_link(self, asset, callback):
        try:
            url = self.ctrl.command("asset_link", asset)
        except (OSError, ValueError):
            url = ""
        if url:
            callback(url)
        else:
            message(self, "原链接无法读取", "请检查后台引擎连接，或重新粘贴原链接。")

    def remove(self, asset):
        try:
            self.ctrl.command("remove_file_history", asset)
        except Exception:
            message(self, "记录未移除", "请检查本机任务库是否可写。")
            return
