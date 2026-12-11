from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import (QApplication, QButtonGroup, QFrame, QHBoxLayout, QLayout, QLineEdit,
                               QHeaderView, QScrollArea, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)
from shared.engine.download import file_extension

from .common import (ComboBox, EmptyState, add_search_icon, badge, button, card, duration, label, message, open_directory,
                     open_path, open_with_default, page, pick_open_program, size, style_property)

from .torrent_dialogs import COMMAND_ERRORS

KINDS = {"video": "视频", "audio": "音频", "animation": "动图", "cover": "封面"}
SORTS = (("最新保存", "created", True), ("最早保存", "created", False),
         ("文件从大到小", "size", True), ("文件从小到大", "size", False), ("名称 A→Z", "name", False))


class CollectionCard(QFrame):
    def __init__(self, controller, row):
        super().__init__()
        self.ctrl, self.row = controller, row
        self.setObjectName("card")
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        body = QVBoxLayout(self)
        body.setContentsMargins(18, 18, 18, 18)
        body.setSpacing(10)
        body.addWidget(label(row["title"], "sectionTitle", True))
        self.details = label("", "measurement", True)
        body.addWidget(self.details)
        actions = QHBoxLayout()
        actions.addWidget(button("打开目录", lambda: open_path(self, self.row["rootPath"]), "soft", icon="folder-open"))
        if row["fileCount"] == 1:
            actions.addWidget(button("打开文件", self.open_single, icon="play"))
        self.expand = button("展开文件", self.toggle_files, icon="down")
        actions.addWidget(self.expand)
        actions.addStretch()
        body.addLayout(actions)
        self.members_panel = QWidget()
        member_layout = QVBoxLayout(self.members_panel)
        member_layout.setContentsMargins(0, 0, 0, 0)
        self.members = QTreeWidget()
        self.members.setAccessibleName("合集文件")
        self.members.setHeaderLabels(["文件", "大小", "状态"])
        self.members.setRootIsDecorated(False)
        self.members.setUniformRowHeights(True)
        self.members.setMaximumHeight(280)
        self.members.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.members.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.members.header().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.members.itemDoubleClicked.connect(lambda *_: self.open_selected())
        member_layout.addWidget(self.members)
        member_actions = QHBoxLayout()
        self.open_member = button("打开所选文件", self.open_selected, "soft", icon="play")
        self.show_member = button("在目录中显示", lambda: self.open_selected(select=True), icon="folder-open")
        member_actions.addWidget(self.open_member)
        member_actions.addWidget(self.show_member)
        member_actions.addStretch()
        member_layout.addLayout(member_actions)
        self.members.currentItemChanged.connect(self.update_member_actions)
        body.addWidget(self.members_panel)
        self.members_panel.hide()
        self.update_member_actions()
        self.update_status(row)

    def update_status(self, row):
        self.row = row
        status = "部分文件已移动或无法读取" if row["status"] == "missing" else "已保存"
        self.details.setText(f"{row['fileCount']} 个文件 · {size(row['totalBytes'])} · {status}")

    def read_members(self):
        try:
            return self.ctrl.torrent_collection_files(self.row["id"])
        except COMMAND_ERRORS as exc:
            message(self, "无法读取合集", str(exc) or "请检查成品目录是否还在。")
            return None

    def toggle_files(self):
        if not self.members_panel.isHidden():
            self.members_panel.hide()
            self.expand.setText("展开文件")
            return
        rows = self.read_members()
        if rows is None:
            return
        self.members.clear()
        items = []
        for row in rows:
            state = "找不到文件" if row["status"] == "missing" else "已保存"
            item = QTreeWidgetItem([row["path"], size(row["size"]), state])
            item.setData(0, Qt.ItemDataRole.UserRole, row["absolutePath"])
            items.append(item)
        self.members.addTopLevelItems(items)
        if items:
            self.members.setCurrentItem(items[0])
        self.members_panel.show()
        self.expand.setText("收起文件")

    def open_single(self):
        rows = self.read_members()
        if rows:
            open_with_default(self, rows[0]["absolutePath"], "file", self.ctrl.preferences)

    def update_member_actions(self, *_):
        selected = self.members.currentItem() is not None
        self.open_member.setEnabled(selected)
        self.show_member.setEnabled(selected)

    def open_selected(self, *, select=False):
        item = self.members.currentItem()
        if item is None:
            return
        path = item.data(0, Qt.ItemDataRole.UserRole)
        if select:
            open_path(self, path, select=True)
        else:
            open_with_default(self, path, "file", self.ctrl.preferences)


class Library(QWidget):
    def __init__(self, controller, reconvert, redownload):
        super().__init__()
        self.ctrl, self.reconvert, self.redownload = controller, reconvert, redownload
        self.category, self.rendered = "media", None
        self.library_input = None
        self.located = None
        self.cards = {}
        self.cached_cards = {}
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
        for key, title in (("media", "影音成品"), ("file", "通用文件下载"), ("torrent", "磁力合集")):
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

    def locate_collection(self, collection_id):
        return self.locate("torrent", collection_id)

    def locate(self, category, asset_id):
        rows = self.ctrl.torrent_collections() if category == "torrent" else self.ctrl.assets(category)
        asset = next((row for row in rows if row["id"] == asset_id), None)
        if asset is None:
            return False
        self.switch_category(category)
        name = asset["title"] if category == "torrent" else asset["name"]
        if self.search.text().strip().casefold() not in name.casefold():
            self.search.clear()
        kind = file_extension(asset["name"]) if category == "file" else asset.get("kind")
        if category != "torrent" and self.kind.currentData() not in (None, kind):
            self.kind.setCurrentIndex(0)
        self.refresh()
        if self.located in self.cached_cards:
            self.highlight(self.cached_cards[self.located][1], False)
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
        path = settings.default_file_directory() if self.category in ("file", "torrent") else settings.get("destination")
        open_directory(self, path)

    def render_rows(self, rows, all_rows, empty_title, empty_note):
        signature = (self.category, rows, empty_title if not rows else None)
        if signature == self.rendered:
            return
        if self.rendered and self.rendered[0] != self.category:
            for _, widget in self.cached_cards.values():
                widget.deleteLater()
            self.cached_cards.clear()
        self.rendered = signature
        available = {row["id"] for row in all_rows}
        for key in self.cached_cards.keys() - available:
            _, widget = self.cached_cards.pop(key)
            widget.deleteLater()
        visible = {}
        for row in rows:
            key = row["id"]
            current = self.cached_cards.get(key)
            if current is not None and current[0] == row:
                widget = current[1]
            elif (current is not None and self.category == "torrent"
                  and all(current[0][name] == row[name] for name in ("title", "fileCount"))):
                widget = current[1]
                widget.update_status(row)
                self.cached_cards[key] = row, widget
            else:
                if current is not None:
                    current[1].deleteLater()
                widget = (CollectionCard(self.ctrl, row) if self.category == "torrent"
                          else self.asset_card(row, self.category == "file"))
                self.cached_cards[key] = row, widget
                self.highlight(widget, key == self.located)
            visible[key] = widget

        if list(visible.items()) == list(self.cards.items()) and visible:
            return
        self.cards = visible
        visible_widgets = set(visible.values())
        while self.results.count():
            item = self.results.takeAt(self.results.count() - 1)
            if widget := item.widget():
                if isinstance(widget, EmptyState):
                    widget.deleteLater()
                if widget not in visible_widgets:
                    widget.hide()
        if not rows:
            self.results.addWidget(EmptyState("folder", empty_title, empty_note))
        for widget in visible.values():
            self.results.addWidget(widget)
            widget.show()
        self.results.addStretch()

    def refresh_collections(self, collections, term, sort):
        rows = [row for row in collections if term in row["title"].casefold()]
        _, field, descending = SORTS[sort]
        sort_keys = {"name": lambda row: row["title"].casefold(),
                     "created": lambda row: row["createdAt"], "size": lambda row: row["totalBytes"]}
        rows.sort(key=sort_keys[field], reverse=descending)
        title = "没有匹配的合集" if term else "暂无磁力合集"
        note = "可换一个关键词。" if term else "下载完成的磁力与种子文件会归在这里。"
        self.render_rows(rows, collections, title, note)

    def refresh(self):
        torrent = self.category == "torrent"
        assets = self.ctrl.torrent_collections() if torrent else self.ctrl.assets(self.category)
        term = self.search.text().strip().casefold()
        sort = self.sort.currentIndex()
        current = self.category, term, self.kind.currentData(), sort, assets
        if current == self.library_input:
            return
        self.library_input = current
        self.kind.setVisible(not torrent)
        self.search.setPlaceholderText("按合集标题搜索" if torrent else "按文件名搜索")
        self.search.setAccessibleName(self.search.placeholderText())
        if torrent:
            self.refresh_collections(assets, term, sort)
            return
        files_view = self.category == "file"
        extensions = sorted({file_extension(row["name"]) for row in assets}) if files_view else ()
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
            self.library_input = self.category, term, kind, sort, assets
        rows = [row for row in assets if (kind is None or
                (file_extension(row["name"]) if files_view else row["kind"]) == kind)
                and term in row["name"].casefold()]
        _, field, descending = SORTS[sort]
        sort_keys = {"name": lambda row: row["name"].casefold(),
                     "created": lambda row: datetime.fromisoformat(row["created"]).timestamp(),
                     "size": lambda row: row["size"]}
        rows.sort(key=sort_keys[field], reverse=descending)
        filtered = bool(term) or kind is not None
        title = "暂无下载文件" if files_view else "暂无影音成品"
        note = "可在首页粘贴直链开始下载。" if files_view else "下载或转换完成的影音文件会显示在这里。"
        if filtered:
            title, note = "没有匹配的文件", "可换一个关键词或调整筛选条件。"
        self.render_rows(rows, assets, title, note)

    def asset_card(self, row, files_view):
        pane, body = card()
        pane.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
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
        return pane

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
