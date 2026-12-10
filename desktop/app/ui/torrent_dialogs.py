"""Desktop dialogs for installing torrent support and confirming file selection."""
import shutil
import time
from collections import defaultdict
from pathlib import Path, PurePosixPath

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (QCheckBox, QDialog, QHBoxLayout, QHeaderView, QLineEdit, QProgressBar,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from shared.engine.errors import MediaError

from ..repository import Conflict
from .common import add_search_icon, button, files, label, size
from .media_tools import update_progress

COMMAND_ERRORS = (OSError, ValueError, MediaError, Conflict)
TOOLS_STAGES = {
    "download": "正在下载离线包", "extract": "正在校验并解包", "self_test": "正在检查能否正常运行",
    "commit": "正在启用磁力下载", "cancelling": "正在取消安装", "cancelled": "安装已取消",
    "failed": "安装失败，请重试或导入离线包",
}


def tools_action(state):
    if state.get("installing"):
        return "查看安装进度"
    return "从本地离线包一键启用" if state.get("bundledAvailable") else "一键下载并安装"


def tools_description(state):
    if state.get("ready") and not state.get("installing"):
        return "已启用磁力下载"
    text = TOOLS_STAGES.get(state.get("stage"))
    if not text:
        return "有本地离线包可启用" if state.get("bundledAvailable") else "尚未启用"
    if state.get("percent") is not None:
        text += f" {state['percent']}%"
    return text


class TorrentToolsDialog(QDialog):
    def __init__(self, parent, controller):
        super().__init__(parent)
        self.ctrl = controller
        self.retry_path = None
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("启用磁力下载")
        self.setMinimumWidth(490)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(12)
        layout.addWidget(label("磁力下载扩展包", "sectionTitle"))
        layout.addWidget(label("扩展包约 4.8 MB，启用后就能读取磁力链接和种子文件。", "muted", True))
        self.feedback = label("", "muted", True)
        layout.addWidget(self.feedback)
        self.progress = QProgressBar()
        self.progress.setAccessibleName("磁力扩展包安装进度")
        self.progress.setTextVisible(False)
        layout.addWidget(self.progress)
        actions = QHBoxLayout()
        self.install = button("", self.start, "primary", icon="download")
        self.import_button = button("导入本地离线包（.whl）", self.import_wheel, icon="file-add")
        self.dismiss = button("关闭", self.dismiss_or_cancel)
        for control in (self.install, self.import_button, self.dismiss):
            actions.addWidget(control)
        layout.addLayout(actions)
        controller.changed.connect(self.refresh)
        self.refresh()

    def start(self):
        if self.retry_path:
            self.run_command(self.ctrl.torrent_tools_import, self.retry_path)
        else:
            self.run_command(self.ctrl.torrent_tools_install)

    def import_wheel(self):
        chosen = files(self, "选择磁力离线包", "离线包 (*.whl)")
        if chosen:
            self.retry_path = chosen[0]
            self.run_command(self.ctrl.torrent_tools_import, self.retry_path)

    def run_command(self, command, *args):
        try:
            command(*args)
        except COMMAND_ERRORS as exc:
            self.feedback.setText(str(exc) or "暂时无法连接后台，请重试。")

    def dismiss_or_cancel(self):
        if self.ctrl.torrent_tools().get("installing"):
            self.run_command(self.ctrl.torrent_tools_cancel)
        else:
            self.reject()

    def refresh(self):
        state = self.ctrl.torrent_tools()
        active, stage = state.get("installing"), state.get("stage")
        if state.get("ready") and not active and stage != "failed":
            QTimer.singleShot(0, self, self.accept)
            return
        self.install.setEnabled(not active)
        if self.retry_path and stage in ("failed", "cancelled"):
            self.install.setText("重试上次导入")
        else:
            self.install.setText(tools_action(state) if not active else "正在安装")
        self.import_button.setEnabled(not active)
        self.dismiss.setText("取消安装" if active else "关闭")
        self.dismiss.setEnabled(stage not in ("cancelling", "commit"))
        self.feedback.setText(tools_description(state))
        update_progress(self.progress, state)


def guide_torrent(parent, controller, continuation=None, *, import_now=False):
    dialog = TorrentToolsDialog(parent.window(), controller)
    if continuation:
        dialog.accepted.connect(lambda: QTimer.singleShot(0, parent, continuation))
    dialog.open()
    if import_now:
        QTimer.singleShot(0, dialog, dialog.import_wheel)
    return dialog


class TorrentSelectionDialog(QDialog):
    page_size = 200
    diagnosis_delay = 20
    page_loaded = Signal(object)

    def __init__(self, parent, controller, task_id):
        super().__init__(parent)
        self.ctrl, self.task_id = controller, task_id
        self.rows = {}
        self.selected = set()
        self.nodes = {}
        self.started = time.monotonic()
        self.was_blocked = False
        self.limit = self.page_size
        self.load_state = "idle"
        self.failure = ""
        self.closed = False
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("选择要下载的文件")
        self.resize(680, 530)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(12)
        self.title = label("选择要下载的文件", "sectionTitle", True)
        layout.addWidget(self.title)
        self.status = label("", "muted", True)
        layout.addWidget(self.status)
        self.error = label("", "warning", True)
        self.error.hide()
        layout.addWidget(self.error)
        self.diagnosis = label("", "warning", True)
        self.diagnosis.hide()
        layout.addWidget(self.diagnosis)

        self.selection = QWidget()
        body = QVBoxLayout(self.selection)
        body.setContentsMargins(0, 0, 0, 0)
        filters = QHBoxLayout()
        self.query, self.suffix = QLineEdit(), QLineEdit()
        for field, caption, limit in ((self.query, "搜索文件名或文件夹", 512), (self.suffix, "后缀，如 mp4", 32)):
            field.setAccessibleName(caption)
            field.setPlaceholderText(caption)
            field.setMaxLength(limit)
            field.textChanged.connect(self.filter_changed)
            filters.addWidget(field, 2 if field is self.query else 1)
        add_search_icon(self.query)
        body.addLayout(filters)
        self.tree = QTreeWidget()
        self.tree.setAccessibleName("种子文件清单")
        self.tree.setHeaderLabels(["文件与文件夹", "大小"])
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.setUniformRowHeights(True)
        self.tree.itemChanged.connect(self.checked)
        body.addWidget(self.tree, 1)
        self.more = button("加载更多文件", self.load_more, icon="down")
        body.addWidget(self.more, 0, Qt.AlignmentFlag.AlignHCenter)
        target = QHBoxLayout()
        self.destination = label("", "muted", True)
        target.addWidget(self.destination, 1)
        target.addWidget(button("选择保存目录", self.choose_destination, icon="folder-open"))
        body.addLayout(target)
        self.space = label("", "muted")
        body.addWidget(self.space)
        self.sequential = QCheckBox("按顺序优先下载")
        body.addWidget(self.sequential)
        layout.addWidget(self.selection, 1)
        self.selection.hide()

        actions = QHBoxLayout()
        self.total = label("", "muted")
        self.cancel = button("取消任务", self.cancel_task, icon="stop")
        self.retry = button("重试获取清单", self.retry_task, icon="retry")
        self.settings_button = button("前往磁力设置", self.open_settings, icon="settings")
        self.settings_button.hide()
        self.start_button = button("开始下载", self.confirm, "primary", icon="download")
        actions.addWidget(self.total, 1)
        actions.addWidget(self.cancel)
        actions.addWidget(self.retry)
        actions.addWidget(self.settings_button)
        actions.addWidget(button("关闭", self.reject))
        actions.addWidget(self.start_button)
        layout.addLayout(actions)
        self.finished.connect(self.on_finished)
        self.page_loaded.connect(self.accept_page, Qt.ConnectionType.QueuedConnection)
        controller.changed.connect(self.refresh)
        self.timer = QTimer(self, interval=1000)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        self.refresh()

    def on_finished(self):
        self.closed = True
        self.timer.stop()

    def open_settings(self):
        parent = self.parentWidget()
        navigate = getattr(parent.window(), "open_torrent_settings", None) if parent is not None else None
        self.reject()
        if callable(navigate):
            navigate()

    def waiting_diagnosis(self, list_peers, handshaked, use_proxy):
        if handshaked > 0:
            return f"已与 {handshaked} 个节点建立连接，正在等待对方传回文件清单，请再稍候片刻。"
        if use_proxy is None:
            use_proxy = (self.ctrl.preferences.get("torrentUseProxy")
                         and self.ctrl.preferences.get("proxyMode") != "direct")
        if list_peers >= 10:
            if use_proxy:
                return (f"已通过代理找到 {list_peers} 个候选地址，但暂无回应标准协议的活人节点。"
                        "这条资源很可能已断种或仅存于商业云盘缓存，纯本地工具通常无法下载。")
            return (f"加速节点已返回 {list_peers} 个候选地址，但暂无愿意回应标准协议的活人节点。"
                    "这条资源可能已断种，或仅存于商业云盘缓存；若为海外资源，也可前往磁力设置开启代理后再重试。")
        if use_proxy:
            return "通过当前代理暂未找到可用节点，请检查代理节点是否支持磁力转发，或前往磁力设置切回直连后再试。"
        return ("暂未从公开加速节点找到足够资源，可能是资源较冷门，或当前宽带限制了磁力连接。"
                "建议前往磁力设置做一次网络体检，或尝试开启代理后再重试。")

    def refresh(self):
        if self.closed:
            return
        row = self.ctrl.torrent_job(self.task_id) or {}
        state = row.get("contentState")
        ready = state == "awaiting_selection"
        waiting = state in ("metadata", "queued") and row.get("canRetryMetadata", True)
        error = self.failure or row.get("errorMessage") or ""
        diagnosis = ""
        if waiting:
            if self.was_blocked and not error:
                self.started = time.monotonic()
            if error:
                status = "获取文件清单受阻，请先处理下方提示"
            elif row.get("userIntent") == "pause":
                status = "获取文件清单已暂停"
            else:
                seconds = int(time.monotonic() - self.started)
                list_peers, handshaked = row.get("listPeers", 0), row.get("handshakedPeers", 0)
                status = f"正在获取文件清单 · 已等待 {seconds} 秒 · "
                status += (f"已找到 {list_peers} 个候选地址 · 已握手 {handshaked} 个" if list_peers > 0 else
                           "正在向加速节点寻源…")
                if seconds >= self.diagnosis_delay:
                    diagnosis = self.waiting_diagnosis(list_peers, handshaked, row.get("usingProxy"))
        elif ready:
            status = "请勾选要下载的文件" if self.load_state == "done" else "正在读取文件清单…"
        else:
            status = {"failed": "获取文件清单失败", "cancelled": "任务已取消"}.get(state, "任务已处理或找不到了")
        self.title.setText(row.get("title") or "选择要下载的文件")
        self.status.setText(status)
        self.error.setText(error)
        self.error.setVisible(bool(error))
        self.diagnosis.setText(diagnosis)
        self.diagnosis.setVisible(bool(diagnosis))
        self.settings_button.setVisible(bool(error or diagnosis))
        self.was_blocked = bool(error)
        self.selection.setVisible(ready and self.load_state == "done")
        self.total.setVisible(ready)
        self.start_button.setVisible(ready)
        self.start_button.setEnabled(ready and self.load_state == "done" and self.selected_bytes() > 0)
        self.cancel.setVisible(waiting or ready)
        self.retry.setVisible(waiting or self.load_state == "failed" or
                              (state == "failed" and row.get("canRetryMetadata", False)))
        if ready and self.load_state == "idle":
            self.destination.setText(row["destination"])
            self.update_space()
            self.request_page(0)

    def request_page(self, offset):
        self.load_state = "loading"
        try:
            future = self.ctrl.command_future("torrent_list_files", self.task_id, "", "", offset, self.page_size,
                                              prepare=lambda page: page)
            future.add_done_callback(self.notify_page)
        except COMMAND_ERRORS as exc:
            self.load_failed(exc)

    def notify_page(self, future):
        try:
            self.page_loaded.emit(future)
        except RuntimeError:
            # The dialog may have closed while the engine was reading a page.
            return

    def accept_page(self, future):
        if self.closed:
            return
        try:
            page = future.result()
        except COMMAND_ERRORS as exc:
            self.load_failed(exc)
            return
        for row in page["files"]:
            self.rows[row["index"]] = row
            if row["selected"]:
                self.selected.add(row["index"])
        offset = page["offset"] + len(page["files"])
        if offset < page["total"] and page["files"]:
            self.request_page(offset)
        else:
            self.load_state = "done"
            self.render_tree()
            self.refresh()

    def load_failed(self, exc):
        self.load_state = "failed"
        self.failure = "读不了文件清单。 " + str(exc)
        self.refresh()

    def filter_changed(self):
        self.limit = self.page_size
        if self.load_state == "done":
            self.render_tree()

    def load_more(self):
        self.limit += self.page_size
        self.render_tree()

    def render_tree(self):
        query, suffix = self.query.text().strip().casefold(), self.suffix.text().strip().casefold().lstrip(".")
        matches = [(row, PurePosixPath(row["path"])) for row in self.rows.values()
                   if query in row["path"].casefold()]
        matches = [(row, path) for row, path in matches if not suffix or path.suffix.casefold().lstrip(".") == suffix]
        groups = defaultdict(list)
        for row, path in matches:
            for depth in range(1, len(path.parts)):
                groups[path.parts[:depth]].append(row["index"])
        collapsed = {key for key, item in self.nodes.items() if isinstance(key, tuple) and not item.isExpanded()}
        self.nodes.clear()
        with QSignalBlocker(self.tree):
            self.tree.clear()
            for row, path in matches[:self.limit]:
                parent = self.tree
                for depth, name in enumerate(path.parts[:-1], 1):
                    key = path.parts[:depth]
                    if key not in self.nodes:
                        indices = groups[key]
                        self.add_item(parent, key, name, indices, sum(self.rows[i]["size"] for i in indices))
                        self.nodes[key].setExpanded(key not in collapsed)
                    parent = self.nodes[key]
                self.add_item(parent, row["index"], path.name, [row["index"]], row["size"])
        self.more.setVisible(len(matches) > self.limit)
        self.status.setText("请勾选要下载的文件" if matches else "没有符合筛选条件的文件")
        self.update_total()

    def add_item(self, parent, key, name, indices, amount):
        item = QTreeWidgetItem(parent, [name, size(amount)])
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        item.setData(0, Qt.ItemDataRole.UserRole, indices)
        item.setCheckState(0, self.check_state(indices))
        self.nodes[key] = item

    def check_state(self, indices):
        count = sum(index in self.selected for index in indices)
        if not count:
            return Qt.CheckState.Unchecked
        return Qt.CheckState.Checked if count == len(indices) else Qt.CheckState.PartiallyChecked

    def checked(self, item, column):
        if column != 0:
            return
        indices = item.data(0, Qt.ItemDataRole.UserRole)
        if item.checkState(0) == Qt.CheckState.Checked:
            self.selected.update(indices)
        else:
            self.selected.difference_update(indices)
        with QSignalBlocker(self.tree):
            for node in self.nodes.values():
                node.setCheckState(0, self.check_state(node.data(0, Qt.ItemDataRole.UserRole)))
        self.update_total()

    def selected_bytes(self):
        return sum(self.rows[index]["size"] for index in self.selected)

    def update_total(self):
        amount = self.selected_bytes()
        self.total.setText(f"已选 {len(self.selected)} 个文件 · {size(amount)}")
        self.start_button.setEnabled(self.load_state == "done" and amount > 0)

    def choose_destination(self):
        chosen = files(self, "选择磁力文件保存目录", "", directory=True)
        if chosen:
            self.destination.setText(chosen[0])
            self.update_space()

    def update_space(self):
        path = Path(self.destination.text())
        try:
            existing = next(folder for folder in (path, *path.parents) if folder.is_dir())
            self.space.setText(f"目标磁盘剩余 {size(shutil.disk_usage(existing).free)}")
        except (OSError, StopIteration, ValueError):
            self.space.setText("暂时查不到目标磁盘的剩余空间")

    def retry_task(self):
        self.failure = ""
        self.started = time.monotonic()
        if self.load_state == "failed":
            self.rows.clear()
            self.selected.clear()
            self.request_page(0)
        else:
            self.run_action("retry_metadata")
        self.refresh()

    def cancel_task(self):
        if self.run_action("cancel"):
            self.reject()

    def run_action(self, action):
        try:
            self.ctrl.torrent_action(self.task_id, action)
            return True
        except COMMAND_ERRORS as exc:
            self.failure = str(exc) or "操作没有完成，请重试。"
            self.refresh()
            return False

    def confirm(self):
        try:
            self.ctrl.torrent_confirm(self.task_id, sorted(self.selected), self.destination.text(),
                                      self.sequential.isChecked())
        except COMMAND_ERRORS as exc:
            self.failure = str(exc) or "无法开始下载，请检查保存目录和剩余空间。"
            self.update_space()
            self.refresh()
        else:
            self.accept()


def select_torrent_files(parent, controller, task_id):
    dialog = TorrentSelectionDialog(parent.window(), controller, task_id)
    dialog.open()
    return dialog
