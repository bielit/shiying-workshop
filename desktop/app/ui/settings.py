import re
import threading
from copy import deepcopy
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QSize, Qt, Signal, QUrl
from PySide6.QtGui import QDesktopServices, QIcon
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFileDialog, QFormLayout, QFrame, QGridLayout,
                               QHBoxLayout, QInputDialog, QLineEdit, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSpinBox,
                               QTabWidget, QVBoxLayout, QWidget)
from shared.engine.errors import MediaError
from shared.engine.extract import SilentLogger
from shared.engine.policy import parse_cookies
from shared.engine.runtime_paths import bundled

from ..config import (CLOSE_MODES, FROZEN, OPEN_MODES, THEME_MODES, TORRENT_DEFAULTS, TORRENT_MAX_LIMIT_KBPS,
                      relative_folder, valid_torrent_port)
from ..automation.rules import RANGES
from ..repository import Conflict, uid
from ..torrent_policy import MAX_TRACKERS, PUBLIC_TRACKERS, filter_trackers
from ..update_check import PROJECT_URL, RELEASES_URL
from .appearance import apply_theme
from .common import (ComboBox, button, card, confirm, files, install_wheel_guard, label, message, open_path, open_program,
                     page, style_property, valid_open_program)
from .icons import IconLabel, bind
from .media_tools import guide_media, media_state, update_progress
from .torrent_dialogs import COMMAND_ERRORS, guide_torrent, tools_action, tools_description

MODES = {"system": "跟随系统代理", "manual": "手动填写代理地址", "direct": "直连"}
ACCESS_MODES = {"loopback": "仅本机", "lan": "局域网", "public": "公网 HTTPS"}
GUARD_LABELS = {
    "maxSizeMb": "单件体积上限（MB）", "maxDurationSeconds": "原始时长上限（秒）",
    "reuseSeconds": "复用窗口（秒，0 关闭）", "requestsPerMinute": "全局每分钟接单",
    "keyPerMinute": "每钥匙每分钟接单", "callerPerMinute": "每来源每分钟接单",
    "maxConcurrent": "自动化总并发", "callerConcurrent": "每来源并发",
    "ttlMinutes": "临时区有效期（分钟）", "tempQuotaMb": "临时区总容量（MB）",
}
SECTIONS = ("常规与外观", "下载与路径", "网络与登录", "自动化与机器人", "工具", "磁力下载", "关于")
GENERAL, DOWNLOAD, NETWORK, AUTOMATION, TOOLS, TORRENT, ABOUT = range(len(SECTIONS))
READONLY_SECTIONS = {TOOLS: "本机工具 · 只读", ABOUT: "关于直存 · 只读"}
PREFERENCE_KEYS = {
    GENERAL: ("themeMode", "closeMode", "openMode", "openApps"),
    DOWNLOAD: ("destination", "downloadThreads", "downloadRetries", "autoSortBySuffix",
               "savedPathId", "savedPaths", "suffixRules"),
    NETWORK: ("proxyMode", "proxyAddress"),
    TORRENT: tuple(TORRENT_DEFAULTS),
}


class SettingsView(QWidget):
    browser_result = Signal(object)
    tracker_result = Signal(object)
    torrent_diagnosis_result = Signal(object)
    update_check_result = Signal(object)

    def __init__(self, controller, repair):
        super().__init__()
        install_wheel_guard()
        self.ctrl = controller
        self.editing = None
        self.original, self.draft = {}, {}
        self.cookie_action = None
        self.cookie_rows = None
        self.browser_busy = False
        self.browser_discarded = False
        self.listener_draft = None
        self.key_draft = []
        self.auto_original = None
        self.original_selection = ()
        self.tracker_request = None
        self.latest_release_url = RELEASES_URL
        self.tracker_result.connect(self.trackers_received, Qt.ConnectionType.QueuedConnection)
        self.torrent_diagnosis_result.connect(self.torrent_diagnosis_received, Qt.ConnectionType.QueuedConnection)
        self.update_check_result.connect(self.update_check_received, Qt.ConnectionType.QueuedConnection)
        pane, layout = page("设置", "管理界面外观、保存位置、网络和本机工具。")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(pane)
        self.draft_notice = label("", "warning", True)
        layout.addWidget(self.draft_notice)
        self.tabs = QTabWidget()
        self.tabs.setAccessibleName("设置分类")
        self.tabs.tabBar().setExpanding(False)
        layout.addWidget(self.tabs, 1)
        self.sections = []
        self.bars = {}
        for index, title in enumerate(SECTIONS):
            tab = QWidget()
            section = QVBoxLayout(tab)
            section.setContentsMargins(0, 8, 0, 0)
            section.setSpacing(12)
            banner = QFrame()
            banner.setObjectName("editBanner")
            tools = QHBoxLayout(banner)
            tools.setContentsMargins(12, 6, 8, 6)
            marker = IconLabel("lock", 16, "normal")
            tools.addWidget(marker)
            feedback = label(READONLY_SECTIONS.get(index, ""), "muted", True)
            tools.addWidget(feedback, 1)
            if index not in READONLY_SECTIONS:
                edit = button("编辑", lambda _, i=index: self.begin_edit(i), icon="edit")
                save = button("确认更改", self.save_edit, "soft", icon="check")
                undo = button("撤销", self.discard_edit, "undo", icon="undo")
                for control in (edit, save, undo):
                    tools.addWidget(control)
                self.bars[index] = (feedback, edit, save, undo)
            else:
                banner.setMinimumHeight(46)
            section.addWidget(banner)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            panel = QWidget()
            body = QVBoxLayout(panel)
            body.setContentsMargins(0, 0, 4, 0)
            body.setSpacing(14)
            scroll.setWidget(panel)
            section.addWidget(scroll, 1)
            self.sections.append((panel, body))
            self.tabs.addTab(tab, title)

        appearance, options = card()
        self.theme = ComboBox()
        self.theme.setAccessibleName("界面外观")
        for mode, caption in THEME_MODES.items():
            self.theme.addItem(caption, mode)
        appearance_label = label("界面外观", "sectionTitle")
        appearance_label.setBuddy(self.theme)
        options.addWidget(appearance_label)
        options.addWidget(self.theme)
        close_mode = self.close_mode = ComboBox()
        close_mode.setAccessibleName("关闭窗口时")
        for mode, caption in CLOSE_MODES.items():
            close_mode.addItem(caption, mode)
        options.addWidget(label("关闭窗口时"))
        options.addWidget(close_mode)
        self.sections[GENERAL][1].addWidget(appearance)
        self.sections[GENERAL][1].addWidget(self.open_settings())

        folder, save = card()
        save.addWidget(label("默认保存目录", "sectionTitle"))
        self.folder = label(controller.preferences.get("destination"), "muted", True)
        save.addWidget(self.folder)
        row = QHBoxLayout()
        row.addWidget(self.edit_button("选择目录", self.pick))
        row.addWidget(button("打开目录", lambda: open_path(self, self.folder.text())))
        row.addStretch()
        save.addLayout(row)
        self.sections[DOWNLOAD][1].addWidget(folder)
        self.sections[DOWNLOAD][1].addWidget(self.download_settings())

        network, net = card()
        net.addWidget(label("网络代理", "sectionTitle"))
        self.mode = ComboBox()
        self.mode.setAccessibleName("代理模式")
        for key, text in MODES.items():
            self.mode.addItem(text, key)
        self.address = QLineEdit()
        self.address.setAccessibleName("手动代理地址")
        self.address.setPlaceholderText("例如 http://127.0.0.1:7890")
        self.address.setEchoMode(QLineEdit.EchoMode.Password)
        self.mode.currentIndexChanged.connect(self.proxy_state)
        net.addWidget(self.mode)
        net.addWidget(self.address)
        row = QHBoxLayout()
        self.test_button = button("测试连接（推特）", self.test, "soft")
        self.test_button.setToolTip("使用已保存的代理设置测试连接")
        row.addWidget(self.test_button)
        row.addStretch()
        net.addLayout(row)
        self.result = label("", "muted", True)
        net.addWidget(self.result)
        self.sections[NETWORK][1].addWidget(network)
        controller.connection.connect(self.test_result)

        credentials, credentials_form = card()
        credentials_form.addWidget(label("推特登录凭证", "sectionTitle"))
        credentials_form.addWidget(label("仅用于读取你已正常登录且可以观看的视频。凭证会加密保存在本机。", "muted", True))
        self.cookie_status = label("", "muted", True)
        credentials_form.addWidget(self.cookie_status)
        row = QHBoxLayout()
        self.import_button = self.edit_button("导入凭证文件", self.import_file)
        row.addWidget(self.import_button)
        self.export_button = button("导出给手机用", self.export_file, "soft")
        row.addWidget(self.export_button)
        self.clear_button = self.edit_button("清空凭证", self.clear)
        row.addWidget(self.clear_button)
        row.addStretch()
        credentials_form.addLayout(row)
        row = QHBoxLayout()
        self.browser = ComboBox()
        self.browser.setAccessibleName("用于导入凭证的浏览器")
        for display, key in (("微软浏览器", "edge"), ("谷歌浏览器", "chrome"), ("火狐浏览器", "firefox")):
            self.browser.addItem(display, key)
        row.addWidget(self.browser)
        self.browser_button = self.edit_button("从本机浏览器导入", self.import_browser)
        row.addWidget(self.browser_button)
        row.addStretch()
        credentials_form.addLayout(row)
        self.sections[NETWORK][1].addWidget(credentials)
        self.browser_result.connect(self.browser_finished)

        self.add_automation_sections(self.sections[AUTOMATION][1])
        self.add_torrent_settings(self.sections[TORRENT][1])

        tools, tool_form = card()
        tool_form.addWidget(label("音视频扩展包", "sectionTitle"))
        self.media_label = label("", "muted", True)
        tool_form.addWidget(self.media_label)
        self.media_progress = QProgressBar()
        self.media_progress.setTextVisible(False)
        self.media_progress.setAccessibleName("扩展包下载进度")
        tool_form.addWidget(self.media_progress)
        actions = QHBoxLayout()
        self.media_install = button("一键安装音视频扩展包", lambda: guide_media(self, self.ctrl), "primary")
        self.media_remove = button("卸载扩展包释放空间", self.uninstall_tools)
        actions.addWidget(self.media_install)
        actions.addWidget(self.media_remove)
        actions.addWidget(button("查看组件详情", self.inspect_tools, "soft"))
        if not FROZEN:
            actions.addWidget(button("修复本地工具", repair))
        actions.addStretch()
        tool_form.addLayout(actions)
        self.sections[TOOLS][1].addWidget(tools)
        self.add_torrent_tools(self.sections[TOOLS][1])
        self.add_about_section(self.sections[ABOUT][1])
        for _, body in self.sections:
            body.addStretch()
        self.tabs.currentChanged.connect(self.tab_changed)
        self.ctrl.changed.connect(self.reload_preferences)
        self.ctrl.changed.connect(self.refresh_tools)
        self.reload_preferences()
        self.refresh_tools()
        self.refresh_cookies()
        self.update_locks()

    def inspect_tools(self):
        state = media_state(self.ctrl)
        lines = []
        for name in ("ffmpeg", "ffprobe"):
            lines.append(f"{name}\n{state.get(name) or '未找到'}")
        message(self, "运行组件详情", "\n\n".join(lines))

    def add_about_section(self, layout):
        version = self.ctrl.snapshot["product"]["version"]
        info, body = card()
        heading = QHBoxLayout()
        mark = label("")
        mark.setPixmap(QIcon(str(bundled("desktop/app/ui/app_icon.png"))).pixmap(QSize(64, 64), self.devicePixelRatioF()))
        heading.addWidget(mark)
        title = QVBoxLayout()
        title.addWidget(label("关于直存", "sectionTitle"))
        title.addWidget(label(f"当前版本：v{version}"))
        heading.addLayout(title, 1)
        body.addLayout(heading)
        body.addWidget(label("本地优先的视频、文件与磁力下载和格式转换工具。", "muted", True))
        project_url = label(f"项目地址：{PROJECT_URL}", "muted", True)
        project_url.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        body.addWidget(project_url)
        self.about_copy_status = label("", "muted", True)
        self.about_copy_status.hide()
        body.addWidget(self.about_copy_status)
        links = QHBoxLayout()
        links.addWidget(button("打开项目主页", lambda: QDesktopServices.openUrl(QUrl(PROJECT_URL)), "soft"))
        links.addWidget(button("复制项目地址", self.copy_project_url, icon="copy"))
        links.addStretch()
        body.addLayout(links)
        layout.addWidget(info)

        update, update_body = card()
        update_body.addWidget(label("版本更新", "sectionTitle"))
        update_body.addWidget(label("点击检查公开项目页是否有新版本发布，发现新版后可一键前往下载页。", "muted", True))
        actions = QHBoxLayout()
        self.check_update_button = button("检查更新", self.start_update_check, "primary")
        self.open_release_button = button("前往下载页", self.open_latest_release, "soft")
        self.open_release_button.hide()
        actions.addWidget(self.check_update_button)
        actions.addWidget(self.open_release_button)
        actions.addStretch()
        update_body.addLayout(actions)
        self.update_status = label("尚未检查更新。", "muted", True)
        update_body.addWidget(self.update_status)
        self.update_notes = label("", "muted", True)
        self.update_notes.hide()
        update_body.addWidget(self.update_notes)
        layout.addWidget(update)

    def copy_project_url(self):
        QApplication.clipboard().setText(PROJECT_URL)
        self.about_copy_status.setText("已复制项目地址到剪贴板。")
        self.about_copy_status.show()

    def open_latest_release(self):
        QDesktopServices.openUrl(QUrl(self.latest_release_url or RELEASES_URL))

    def start_update_check(self):
        if not self.check_update_button.isEnabled():
            return
        self.check_update_button.setEnabled(False)
        self.check_update_button.setText("正在检查更新…")
        self.open_release_button.hide()
        self.update_notes.hide()
        self.update_status.setText("正在连接项目发布页核对最新版本…")
        try:
            future = self.ctrl.command_future("check_update", prepare=lambda result: result)
            future.add_done_callback(self.notify_update_check)
        except Exception:
            self.update_check_received(None)

    def notify_update_check(self, future):
        try:
            self.update_check_result.emit(future)
        except RuntimeError:
            return

    def update_check_received(self, future):
        self.check_update_button.setEnabled(True)
        self.check_update_button.setText("检查更新")
        try:
            data = future.result() if future is not None else None
            if not isinstance(data, dict) or not data.get("latestVersion"):
                raise ValueError("暂时无法获取最新版本信息，请稍后重试。")
        except Exception as exc:
            self.latest_release_url = RELEASES_URL
            self.open_release_button.setText("打开发布页查看")
            self.open_release_button.show()
            self.update_notes.hide()
            self.update_status.setText(str(exc) or "暂时无法连接更新服务器，请检查网络或代理后重试。")
            return
        self.latest_release_url = data.get("releaseUrl") or RELEASES_URL
        latest = data["latestVersion"]
        published = f"（发布于 {data['publishedDate']}）" if data.get("publishedDate") else ""
        if data.get("hasUpdate"):
            self.update_status.setText(f"发现新版本 v{latest}{published}，可点击下方按钮前往下载页。")
            self.open_release_button.setText("前往下载页")
            self.open_release_button.show()
            if data.get("notes"):
                self.update_notes.setText("更新说明：\n" + data["notes"])
                self.update_notes.show()
            else:
                self.update_notes.hide()
        else:
            self.update_status.setText(f"当前已是最新版本（v{data.get('currentVersion') or latest}）。")
            self.open_release_button.hide()
            self.update_notes.hide()

    def refresh_tools(self):
        state = media_state(self.ctrl)
        text = state.get("sourceLabel", "正在检查……")
        detail = state.get("error") or state.get("message")
        if detail:
            text += " · " + detail
        if state.get("stage") == "download" and state.get("percent") is not None:
            text += f" {state['percent']}%"
        if state.get("source") == "extension" and not state.get("canUninstall") and not state.get("installing"):
            text += " · 请等待音视频任务结束后再卸载。"
        self.media_label.setText(text)
        self.media_install.setVisible(not state["ready"] or state.get("installing", False))
        self.media_install.setText("查看安装进度" if state.get("installing") else "一键安装音视频扩展包")
        self.media_remove.setVisible(state.get("source") == "extension")
        self.media_remove.setEnabled(state.get("canUninstall", False))
        update_progress(self.media_progress, state)
        self.refresh_torrent_tools()

    def uninstall_tools(self):
        if confirm(self, "卸载音视频扩展包", "卸载后可继续下载普通直链。需要格式转换或音画合并时，可以重新安装。",
                   "卸载扩展包"):
            try:
                self.ctrl.command("media_tools_uninstall")
            except (OSError, MediaError, Conflict) as exc:
                message(self, "无法卸载扩展包", str(exc))

    def add_torrent_tools(self, layout):
        pane, body = card()
        body.addWidget(label("磁力下载扩展包（约 4.8 MB）", "sectionTitle"))
        self.torrent_tools_text = label("", "muted", True)
        body.addWidget(self.torrent_tools_text)
        actions = QHBoxLayout()
        self.torrent_install = button("", lambda: guide_torrent(self, self.ctrl), "primary", icon="download")
        self.torrent_import = button("导入本地离线包（.whl）",
                                     lambda: guide_torrent(self, self.ctrl, import_now=True), icon="file-add")
        self.torrent_uninstall = button("卸载磁力扩展包", self.uninstall_torrent_tools, icon="trash")
        for control in (self.torrent_install, self.torrent_import, self.torrent_uninstall):
            actions.addWidget(control)
        actions.addStretch()
        body.addLayout(actions)
        layout.addWidget(pane)

    def refresh_torrent_tools(self):
        state = self.ctrl.torrent_tools()
        ready, active = state.get("ready", False), state.get("installing", False)
        self.torrent_tools_text.setText(tools_description(state))
        self.torrent_install.setText(tools_action(state))
        self.torrent_install.setVisible(not ready or active)
        self.torrent_import.setVisible(not ready and not active)
        self.torrent_uninstall.setVisible(ready and not active)
        self.torrent_uninstall.setEnabled(state.get("canUninstall", False))
        self.torrent_uninstall.setToolTip("" if self.torrent_uninstall.isEnabled() else "请先停止正在运行的磁力任务。")

    def uninstall_torrent_tools(self):
        if not confirm(self, "卸载磁力下载扩展包", "卸载后暂时无法解析磁力或种子，已保存的成品会保留。",
                       "卸载扩展包"):
            return
        try:
            self.ctrl.torrent_tools_uninstall()
        except COMMAND_ERRORS as exc:
            message(self, "无法卸载磁力扩展包", str(exc) or "请先停止正在运行的磁力任务。")

    def add_torrent_settings(self, layout):
        self.add_torrent_diagnosis(layout)
        pane, body = card()
        body.addWidget(label("下载与做种", "sectionTitle"))
        body.addWidget(label("下载时会礼貌地回传已收到的文件片段。上传限速也适用于下载期间，"
                             "做种模式决定下载完成后如何继续回传。", "muted", True))
        form = QFormLayout()
        self.seed_mode = ComboBox()
        for mode, caption in (("moderate", "适度回馈"), ("stop", "下完即停"), ("forever", "持续做种")):
            self.seed_mode.addItem(caption, mode)
        form.addRow("做种模式", self.seed_mode)
        self.seed_mode.currentIndexChanged.connect(self.update_seed_controls)
        ratio = QDoubleSpinBox()
        ratio.setRange(0.1, 100.0)
        ratio.setDecimals(2)
        ratio.setSingleStep(0.1)
        self.torrent_spins = {"torrentShareRatio": ratio}
        form.addRow("分享比上限", ratio)
        for key, caption, minimum, maximum in (
            ("torrentSeedMinutes", "最长做种时间（分钟）", 1, 43200),
            ("torrentUploadLimitKbps", "全局上传限速（KB/s）", 0, TORRENT_MAX_LIMIT_KBPS),
            ("torrentDownloadLimitKbps", "全局下载限速（KB/s，0 不限）", 0, TORRENT_MAX_LIMIT_KBPS),
            ("torrentPort", "磁力连接端口（0 自动）", 0, 65535),
        ):
            control = QSpinBox()
            control.setRange(minimum, maximum)
            form.addRow(caption, control)
            self.torrent_spins[key] = control
        self.torrent_proxy = QCheckBox("使用软件的代理设置")
        form.addRow("连接方式", self.torrent_proxy)
        form.addRow("", label("默认直接联网，更快找到下载节点，也不占用代理流量。如需使用代理，请勾选此项。", "muted", True))
        body.addLayout(form)
        layout.addWidget(pane)

        pane, body = card()
        body.addWidget(label("公开加速节点", "sectionTitle"))
        body.addWidget(label("每行填写一个公开节点地址。获取磁力清单时会使用这些节点；识别为私有种子后立即停用。", "muted", True))
        self.trackers = QPlainTextEdit()
        self.trackers.setAccessibleName("公开加速节点列表")
        self.trackers.setMaximumHeight(185)
        body.addWidget(self.trackers)
        self.trackers_updated = label("", "muted", True)
        body.addWidget(self.trackers_updated)
        actions = QHBoxLayout()
        self.update_trackers = self.edit_button("更新加速节点", self.refresh_trackers)
        actions.addWidget(self.update_trackers)
        actions.addWidget(self.edit_button("恢复默认", self.restore_trackers))
        actions.addStretch()
        body.addLayout(actions)
        layout.addWidget(pane)

    def add_torrent_diagnosis(self, layout):
        pane, body = card()
        body.addWidget(label("磁力网络体检", "sectionTitle"))
        body.addWidget(label("约 5 秒快速检测本机出口网卡、公开加速节点和全网寻源状态，不下载任何文件。", "muted", True))
        self.torrent_diagnose = button("一键网络体检", self.start_torrent_diagnosis, "primary")
        body.addWidget(self.torrent_diagnose, 0, Qt.AlignmentFlag.AlignLeft)
        self.torrent_checks = QWidget()
        grid = QGridLayout(self.torrent_checks)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(2, 1)
        self.torrent_check_rows = []
        for index in range(4):
            row = (label(""), label("", "badge"), label("", "muted", True))
            for column, field in enumerate(row):
                grid.addWidget(field, index, column, Qt.AlignmentFlag.AlignTop)
            self.torrent_check_rows.append(row)
        body.addWidget(self.torrent_checks)
        self.torrent_checks.hide()
        self.torrent_check_summary = label("", "warning", True)
        body.addWidget(self.torrent_check_summary)
        self.torrent_check_summary.hide()
        layout.addWidget(pane)

    def start_torrent_diagnosis(self):
        if not self.torrent_diagnose.isEnabled():
            return
        self.torrent_diagnose.setEnabled(False)
        self.torrent_diagnose.setText("正在体检…")
        self.torrent_checks.hide()
        self.torrent_check_summary.hide()
        try:
            future = self.ctrl.command_future("torrent_diagnose_network", prepare=lambda result: result)
            future.add_done_callback(self.notify_torrent_diagnosis)
        except Exception:
            self.torrent_diagnosis_received(None)

    def notify_torrent_diagnosis(self, future):
        try:
            self.torrent_diagnosis_result.emit(future)
        except RuntimeError:
            return

    def torrent_diagnosis_received(self, future):
        self.torrent_diagnose.setEnabled(True)
        self.torrent_diagnose.setText("一键网络体检")
        badges = {"ok": ("[正常]", "success"), "warn": ("[注意]", "warning"),
                  "error": ("[受阻]", "danger"), "info": ("[说明]", "neutral")}
        try:
            data = future.result() if future is not None else None
            if not isinstance(data, dict) or len(data.get("items", ())) != len(self.torrent_check_rows):
                raise ValueError
            for (title, badge, detail), item in zip(self.torrent_check_rows, data["items"]):
                caption, tone = badges[item["status"]]
                title.setText(item["label"])
                badge.setText(caption)
                style_property(badge, "tone", tone)
                detail.setText(item["detail"])
            self.torrent_check_summary.setText(f"综合建议：{data['summary']}")
        except Exception:
            self.torrent_check_summary.setText("暂时无法完成网络体检，请稍后重试。")
        else:
            self.torrent_checks.show()
        self.torrent_check_summary.show()

    def update_seed_controls(self):
        if not hasattr(self, "torrent_spins"):
            return
        enabled = self.editing == TORRENT and self.seed_mode.currentData() == "moderate"
        for key in ("torrentShareRatio", "torrentSeedMinutes"):
            self.torrent_spins[key].setEnabled(enabled)

    @staticmethod
    def tracker_text(values):
        return "\n".join(values["torrentTrackers"] or PUBLIC_TRACKERS)

    def show_tracker_time(self, stamp):
        self.trackers_updated.setText("最近更新 · " + datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M")
                                      if stamp else "最近更新 · 暂无")

    def refresh_trackers(self):
        if self.tracker_request is not None:
            return
        self.trackers_updated.setText("正在获取公开加速节点…")
        self.update_trackers.setEnabled(False)
        try:
            self.tracker_request = self.ctrl.command_future("torrent_refresh_trackers", False, prepare=lambda result: result)
            self.tracker_request.add_done_callback(self.notify_trackers)
        except COMMAND_ERRORS as exc:
            self.trackers_updated.setText(str(exc) or "获取失败，请重试。")
            self.update_trackers.setEnabled(True)

    def notify_trackers(self, future):
        try:
            self.tracker_result.emit(future)
        except RuntimeError:
            return

    def trackers_received(self, future):
        if self.editing != TORRENT or self.tracker_request is not future:
            return
        self.tracker_request = None
        self.update_trackers.setEnabled(True)
        try:
            data = future.result()
        except COMMAND_ERRORS:
            self.trackers_updated.setText("获取失败，请检查网络或代理后重试。")
            return
        self.draft.update(torrentTrackers=data["trackers"], torrentTrackersUpdatedAt=data["updatedAt"])
        self.trackers.setPlainText(self.tracker_text(self.draft))
        self.show_tracker_time(data["updatedAt"])

    def restore_trackers(self):
        self.tracker_request = None
        self.update_trackers.setEnabled(True)
        self.draft.update(torrentTrackers=[], torrentTrackersUpdatedAt=None)
        self.trackers.setPlainText(self.tracker_text(self.draft))
        self.show_tracker_time(None)

    def save_torrent_settings(self):
        port = self.torrent_spins["torrentPort"].value()
        if not valid_torrent_port(port):
            raise ValueError("端口请输入 0，或 1024 到 65535 之间的数字。")
        self.draft.update({key: field.value() for key, field in self.torrent_spins.items()})
        self.draft.update(torrentSeedMode=self.seed_mode.currentData(), torrentUseProxy=self.torrent_proxy.isChecked())
        lines = [line.strip() for line in self.trackers.toPlainText().splitlines() if line.strip()]
        if lines != self.tracker_text(self.draft).splitlines():
            if len(lines) > MAX_TRACKERS or any(not filter_trackers([url]) for url in lines):
                raise ValueError(f"请填写有效的公开节点地址，最多 {MAX_TRACKERS} 条。")
            self.draft.update(torrentTrackers=filter_trackers(lines), torrentTrackersUpdatedAt=None)
        self.save_preferences()

    @staticmethod
    def edit_button(text, action):
        control = button(text, action)
        control.setProperty("requiresEdit", True)
        return control

    def tab_changed(self, index):
        if index == AUTOMATION and self.auto_state is None and self.editing != AUTOMATION:
            self.refresh_automation()
        self.update_locks()

    def update_locks(self):
        for index, (feedback, edit, save, undo) in self.bars.items():
            unlocked = self.editing == index
            banner = feedback.parentWidget()
            if banner.property("editing") != unlocked:
                style_property(banner, "editing", unlocked)
                bind(banner.findChild(IconLabel), "edit" if unlocked else "lock", size=16,
                     tone="accent" if unlocked else "normal")
            edit.setVisible(not unlocked)
            edit.setEnabled(self.editing is None and (index != AUTOMATION or self.auto_state is not None))
            save.setVisible(unlocked)
            save.setEnabled(not self.browser_busy or index != NETWORK)
            undo.setVisible(unlocked)
            for control in self.sections[index][0].findChildren(QWidget):
                if isinstance(control, (QComboBox, QSpinBox, QDoubleSpinBox, QCheckBox, QPlainTextEdit)) or (
                        isinstance(control, QLineEdit) and not isinstance(control.parentWidget(), QSpinBox)) or (
                        isinstance(control, QPushButton) and control.property("requiresEdit")):
                    control.setEnabled(unlocked)
            if not feedback.text():
                feedback.setText("正在编辑" if unlocked else "只读 · 已锁定")
        self.proxy_state()
        self.update_cookie_controls()
        self.update_seed_controls()
        self.update_trackers.setEnabled(self.editing == TORRENT and self.tracker_request is None)
        self.draft_notice.setVisible(self.editing is not None and self.tabs.currentIndex() != self.editing)
        if self.editing is not None:
            self.draft_notice.setText(f"「{SECTIONS[self.editing]}」有未保存的更改，返回该页签可确认或撤销。")

    def saved_values(self, index):
        return {key: deepcopy(self.ctrl.preferences.get(key)) for key in PREFERENCE_KEYS.get(index, ())}

    def reload_preferences(self):
        for index in PREFERENCE_KEYS:
            if self.editing != index:
                self.load_values(index, self.saved_values(index))

    def load_values(self, index, values):
        if index == GENERAL:
            for control, key in ((self.theme, "themeMode"), (self.close_mode, "closeMode"),
                                 (self.open_mode, "openMode")):
                control.setCurrentIndex(control.findData(values[key]))
            self.reload_open_settings(values["openApps"])
        elif index == DOWNLOAD:
            self.folder.setText(values["destination"])
            for key, control in self.download_spins.items():
                control.setValue(values[key])
            self.automatic.setChecked(values["autoSortBySuffix"])
            self.reload_download_settings(values)
        elif index == NETWORK:
            self.mode.setCurrentIndex(self.mode.findData(values["proxyMode"]))
            self.address.setText(values["proxyAddress"])
        elif index == TORRENT:
            self.seed_mode.setCurrentIndex(self.seed_mode.findData(values["torrentSeedMode"]))
            for key, control in self.torrent_spins.items():
                control.setValue(values[key])
            self.torrent_proxy.setChecked(values["torrentUseProxy"])
            self.trackers.setPlainText(self.tracker_text(values))
            self.show_tracker_time(values["torrentTrackersUpdatedAt"])

    def begin_edit(self, index):
        if self.editing is not None or (index == AUTOMATION and self.auto_state is None):
            return
        self.original = self.saved_values(index)
        self.draft = deepcopy(self.original)
        self.editing = index
        if index == AUTOMATION:
            self.auto_original = deepcopy(self.auto_state)
            self.original_selection = (self.auto_keys.currentData(),)
        elif index == DOWNLOAD:
            self.original_selection = (self.paths.currentData(), self.rules.currentData())
        if self.draft:
            self.load_values(index, self.draft)
        self.bars[index][0].setText("正在编辑")
        self.update_locks()

    def finish_edit(self, feedback):
        index, self.editing = self.editing, None
        if index == TORRENT:
            self.tracker_request = None
            self.load_values(TORRENT, self.saved_values(TORRENT))
        self.original.clear()
        self.draft.clear()
        self.cookie_action = None
        self.listener_draft = None
        self.key_draft.clear()
        self.auto_original = None
        self.original_selection = ()
        self.bars[index][0].setText(feedback)
        self.update_locks()

    def discard_edit(self):
        index = self.editing
        if index is None:
            return
        if self.original:
            self.load_values(index, self.original)
        if index == DOWNLOAD:
            for control, value in zip((self.paths, self.rules), self.original_selection):
                control.setCurrentIndex(max(0, control.findData(value)))
        if index == NETWORK:
            self.browser_discarded = self.browser_busy
            self.cookie_action = None
            self.render_cookies()
        elif index == AUTOMATION:
            self.listener_draft = None
            self.key_draft.clear()
            self.render_automation(self.auto_original)
            self.auto_keys.setCurrentIndex(max(0, self.auto_keys.findData(self.original_selection[0])))
        self.finish_edit("已撤销 · 只读")

    def save_edit(self):
        index = self.editing
        if index is None or (index == NETWORK and self.browser_busy):
            return
        try:
            if index == GENERAL:
                self.draft.update(themeMode=self.theme.currentData(), closeMode=self.close_mode.currentData(),
                                  openMode=self.open_mode.currentData())
                for key, path in self.draft["openApps"].items():
                    if path != self.original["openApps"][key] and path and not valid_open_program(path):
                        raise ValueError("指定程序已无法访问，请重新选择 Windows 程序。")
                self.save_preferences()
                apply_theme(QApplication.instance(), self.draft["themeMode"])
            elif index == DOWNLOAD:
                self.draft.update({key: field.value() for key, field in self.download_spins.items()})
                self.draft.update(autoSortBySuffix=self.automatic.isChecked(), savedPathId=self.default_path.currentData())
                self.save_preferences()
            elif index == NETWORK:
                self.save_network()
            elif index == AUTOMATION:
                self.save_automation()
            elif index == TORRENT:
                self.save_torrent_settings()
        except COMMAND_ERRORS as exc:
            self.bars[index][0].setText("更改未全部保存。 " + (str(exc) or "请检查当前页签中的设置。"))
            return
        self.finish_edit("更改已保存 · 只读")

    def save_preferences(self):
        changes = {key: value for key, value in self.draft.items() if value != self.original[key]}
        if changes:
            self.ctrl.preferences.update(**changes)

    def add_automation_sections(self, layout):
        pane, body = card()
        body.addWidget(label("自动化引擎与护栏", "sectionTitle"))
        self.auto_status = label("正在读取引擎设置……", "muted", True)
        body.addWidget(self.auto_status)
        listener = QHBoxLayout()
        listener.addWidget(self.edit_button("配置监听", self.edit_auto_listener))
        self.web_admin = button("打开 Web 管理台", self.open_web_admin)
        listener.addWidget(self.web_admin)
        listener.addStretch()
        body.addLayout(listener)
        form = QFormLayout()
        self.auto_guard = {}
        for key, (default, minimum, maximum) in RANGES.items():
            field = QSpinBox()
            field.setRange(minimum, maximum)
            field.setValue(default)
            form.addRow(GUARD_LABELS[key], field)
            self.auto_guard[key] = field
        self.auto_accepting = QCheckBox("接收新订单")
        form.addRow("接单状态", self.auto_accepting)
        self.allow_magnet_intake = QCheckBox("允许机器人提交待确认磁力")
        self.allow_magnet_intake.setToolTip("默认关闭。开启后仍需在电脑上确认文件。")
        form.addRow(self.allow_magnet_intake)
        body.addLayout(form)
        row = QHBoxLayout()
        row.addWidget(button("刷新配置", self.refresh_automation))
        row.addStretch()
        body.addLayout(row)
        layout.addWidget(pane)

        keys, body = card()
        body.addWidget(label("大小双钥匙管理", "sectionTitle"))
        self.auto_credentials = label("", "muted", True)
        body.addWidget(self.auto_credentials)
        administrator = QHBoxLayout()
        administrator.addWidget(self.edit_button("设置管理员口令", self.set_auto_password))
        administrator.addWidget(self.edit_button("签发或换发大钥匙", self.rotate_auto_admin))
        administrator.addStretch()
        body.addLayout(administrator)
        self.auto_keys = ComboBox()
        self.auto_keys.setAccessibleName("机器人小钥匙")
        body.addWidget(self.auto_keys)
        small = QHBoxLayout()
        small.addWidget(self.edit_button("签发小钥匙", self.issue_auto_key))
        small.addWidget(self.edit_button("换发", lambda: self.change_auto_key(True)))
        small.addWidget(self.edit_button("吊销", lambda: self.change_auto_key(False)))
        small.addStretch()
        body.addLayout(small)
        self.auto_pending = label("", "muted", True)
        body.addWidget(self.auto_pending)
        layout.addWidget(keys)
        self.auto_state = None
        self.web_admin.setEnabled(False)

    def refresh_automation(self):
        try:
            state = self.ctrl.command("auto_desktop_state")
        except (OSError, ValueError):
            self.auto_status.setText("无法读取引擎设置，请刷新重试。")
            self.web_admin.setEnabled(False)
            return
        self.auto_state = state
        self.render_automation(state, load_guard=self.editing != AUTOMATION)
        self.update_locks()

    def render_automation(self, state, *, load_guard=True):
        guard = state["guardrails"]
        listener = state["listener"]
        address = listener["baseUrl"] if listener["running"] else "监听未启动"
        self.auto_status.setText(f"{ACCESS_MODES[listener['mode']]} · {address} · 配置修订 {guard['settingsRevision']}")
        self.web_admin.setEnabled(listener["running"])
        if load_guard:
            for key, control in self.auto_guard.items():
                control.setValue(guard[key])
            self.auto_accepting.setChecked(guard["accepting"])
            self.allow_magnet_intake.setChecked(guard.get("allowMagnetIntake", False))
        credentials = state["credentials"]
        password = "管理员口令已设置" if credentials["passwordSet"] else "管理员口令未设置"
        mask = credentials["adminKey"]
        self.auto_credentials.setText(password + (" · 大钥匙 " + mask["mask"] if mask else " · 大钥匙未签发"))
        selected = self.auto_keys.currentData()
        self.auto_keys.clear()
        for key in state["keys"]:
            status = "已吊销" if key["revoked"] else "有效"
            date = (key["revokedAt"] or key["createdAt"])[:10]
            self.auto_keys.addItem(f"{key['note']} · {key['mask']} · {date} · {status}", key["id"])
        if self.auto_keys.findData(selected) >= 0:
            self.auto_keys.setCurrentIndex(self.auto_keys.findData(selected))
        self.render_auto_pending()

    def render_auto_pending(self):
        pending = []
        if self.listener_draft is not None:
            pending.append("监听设置待确认")
        if self.key_draft:
            pending.append(f"{len(self.key_draft)} 项凭据操作待确认")
        self.auto_pending.setText(" · ".join(pending))

    def save_automation(self):
        guard = self.auto_original["guardrails"]
        values = {key: field.value() for key, field in self.auto_guard.items()}
        values["accepting"] = self.auto_accepting.isChecked()
        values["allowMagnetIntake"] = self.allow_magnet_intake.isChecked()
        changes = {key: value for key, value in values.items() if value != guard[key]}
        if changes:
            self.auto_original["guardrails"] = self.ctrl.command(
                "auto_settings_update", changes, guard["settingsRevision"])
            self.auto_state["guardrails"] = self.auto_original["guardrails"]
        while self.key_draft:
            name, args = self.key_draft[0]
            result = self.ctrl.command(name, *args)
            self.key_draft.pop(0)
            self.refresh_automation()
            self.auto_original = deepcopy(self.auto_state)
            if token := result.get("token"):
                self.show_auto_token(token)
        if self.listener_draft is not None:
            self.ctrl.command("auto_http_configure", self.listener_draft)
            self.listener_draft = None
            self.render_auto_pending()
        self.refresh_automation()

    def open_web_admin(self):
        if self.auto_state and (base := self.auto_state["listener"]["baseUrl"]):
            QDesktopServices.openUrl(QUrl(base + "/admin"))

    def edit_auto_listener(self):
        if not self.auto_state:
            return
        current = self.auto_state["listener"]
        saved = current.get("configured")
        if saved is None:
            self.bars[AUTOMATION][0].setText("无法读取监听设置，请刷新后重试。")
            return
        draft = self.listener_draft or {}
        saved = saved | draft
        try:
            networks = self.ctrl.command("lan_networks")
        except OSError:
            networks = []
        dialog = QDialog(self)
        dialog.setWindowTitle("自动化与 Web 管理台监听")
        body = QVBoxLayout(dialog)
        form = QFormLayout()
        body.addLayout(form)
        enabled = QCheckBox("启动自动化 HTTP 监听")
        enabled.setChecked(saved["enabled"] if draft else current["running"] or saved["enabled"])
        form.addRow(enabled)
        mode = ComboBox()
        for value, title in ACCESS_MODES.items():
            mode.addItem(title, value)
        mode.setCurrentIndex(mode.findData(saved["mode"]))
        form.addRow("访问档位", mode)
        address = ComboBox()
        address.addItem("请选择本机私网地址", "")
        for item in networks:
            address.addItem(item["address"], item["address"])
        address.setCurrentIndex(max(0, address.findData(saved["address"])))
        form.addRow("局域网 IPv4", address)
        port = QSpinBox()
        port.setRange(1024, 65535)
        port.setValue(saved["port"])
        form.addRow("监听端口", port)
        base = QLineEdit(saved["baseUrl"])
        form.addRow("公网 HTTPS 基址", base)
        cert, key = QLineEdit(saved.get("sslCertFile", "")), QLineEdit(saved.get("sslKeyFile", ""))
        if saved["tlsConfigured"]:
            cert.setPlaceholderText("已配置，留空保留")
            key.setPlaceholderText("已配置，留空保留")
        form.addRow("TLS 证书绝对路径", cert)
        form.addRow("TLS 私钥绝对路径", key)
        drop_tls = QCheckBox("清除已配置的 TLS 路径")
        drop_tls.setChecked("sslCertFile" in draft and not draft["sslCertFile"] and not draft["sslKeyFile"])
        form.addRow(drop_tls)
        status = label("", "muted", True)
        body.addWidget(status)
        row = QHBoxLayout()

        def save():
            changes = {"enabled": enabled.isChecked(), "mode": mode.currentData(), "port": port.value(),
                       "address": address.currentData(), "baseUrl": base.text().strip()}
            if drop_tls.isChecked() or cert.text() or key.text():
                changes["sslCertFile"] = "" if drop_tls.isChecked() else cert.text().strip()
                changes["sslKeyFile"] = "" if drop_tls.isChecked() else key.text().strip()
            if changes["mode"] == "lan" and not changes["address"]:
                status.setText("请选择局域网 IPv4 地址。")
                return
            self.listener_draft = changes
            self.render_auto_pending()
            dialog.accept()

        row.addWidget(button("取消", dialog.reject))
        row.addWidget(button("确定", save, "primary"))
        body.addLayout(row)
        dialog.exec()

    def show_auto_token(self, token):
        dialog = QDialog(self)
        dialog.setWindowTitle("保存新钥匙")
        dialog.resize(565, 140)
        body = QVBoxLayout(dialog)
        body.addWidget(label("明文仅在这里显示一次。请立即妥善保存。", "muted", True))
        field = QLineEdit(token)
        field.setReadOnly(True)
        field.setAccessibleName("新钥匙")
        body.addWidget(field)
        row = QHBoxLayout()
        row.addWidget(button("复制钥匙", lambda: QApplication.clipboard().setText(field.text()), icon="copy"))
        row.addWidget(button("完成", dialog.accept, "primary"))
        body.addLayout(row)
        field.setFocus()
        field.selectAll()
        dialog.exec()

    def change_auto_credentials(self, name, *args):
        self.key_draft.append((name, args))
        self.render_auto_pending()

    def set_auto_password(self):
        value, ok = QInputDialog.getText(self, "管理员口令", "请输入至少 16 个字符的新口令",
                                         QLineEdit.EchoMode.Password)
        if not ok:
            return
        repeated, ok = QInputDialog.getText(self, "管理员口令", "再次输入新口令", QLineEdit.EchoMode.Password)
        if ok and len(value) < 16:
            message(self, "口令太短", "请输入至少 16 个字符的新口令。")
        elif ok and value != repeated:
            message(self, "口令未更新", "两次输入的口令不同。")
        elif ok:
            self.change_auto_credentials("auto_admin_rotate", value, False)

    def rotate_auto_admin(self):
        if confirm(self, "签发管理员大钥匙", "换发会使旧大钥匙和已有管理会话失效。", "签发新钥匙"):
            self.change_auto_credentials("auto_admin_rotate", None, True)

    def issue_auto_key(self):
        note, ok = QInputDialog.getText(self, "签发机器人小钥匙", "输入钥匙备注")
        if ok:
            self.change_auto_credentials("auto_key_issue", note)

    def change_auto_key(self, rotate):
        selected = self.auto_keys.currentData()
        if selected is None:
            return
        action = "换发" if rotate else "吊销"
        if confirm(self, action + "机器人小钥匙", "现有钥匙及其下载链接会立即失效。", action):
            self.change_auto_credentials("auto_key_change", selected, rotate)

    def open_settings(self):
        pane, body = card()
        body.addWidget(label("默认打开方式", "sectionTitle"))
        self.open_mode = ComboBox()
        self.open_mode.setAccessibleName("默认打开策略")
        for mode, caption in OPEN_MODES.items():
            self.open_mode.addItem(caption, mode)
        body.addWidget(self.open_mode)
        self.open_programs = {}
        for key, caption in (("video", "视频默认程序"), ("audio", "音频默认程序"), ("file", "通用文件默认程序")):
            row = QHBoxLayout()
            row.addWidget(label(caption))
            current = label("", "muted", True)
            clear = self.edit_button("清除恢复默认", lambda _, k=key: self.stage_open_program(k, ""))
            choose = self.edit_button("选择程序", lambda _, k=key: self.choose_open_program(k))
            choose.setAccessibleName("选择" + caption)
            clear.setAccessibleName("清除" + caption)
            row.addWidget(current, 1)
            row.addWidget(choose)
            row.addWidget(clear)
            body.addLayout(row)
            self.open_programs[key] = (current, clear)
        return pane

    def reload_open_settings(self, apps):
        for key, (current, _) in self.open_programs.items():
            path = apps[key]
            current.setText(Path(path).name if path else "跟随系统默认")
            current.setToolTip(path)

    def stage_open_program(self, category, path):
        self.draft["openApps"][category] = path
        self.reload_open_settings(self.draft["openApps"])

    def choose_open_program(self, category):
        path = open_program(self)
        if path:
            if valid_open_program(path):
                self.stage_open_program(category, path)
            else:
                message(self, "无法使用该程序", "请选择仍可访问的 Windows 程序 (.exe)。")

    def download_settings(self):
        pane, body = card()
        body.addWidget(label("多线程下载与路径管理", "sectionTitle"))
        form = QFormLayout()
        self.download_spins = {}
        for key, caption, low, high in (("downloadThreads", "默认线程数", 1, 16),
                                        ("downloadRetries", "每片重试次数", 0, 10)):
            spin = QSpinBox()
            spin.setRange(low, high)
            self.download_spins[key] = spin
            form.addRow(caption, spin)
        body.addLayout(form)
        self.automatic = QCheckBox("按后缀自动分文件夹")
        body.addWidget(self.automatic)
        self.default_path = ComboBox()
        self.paths = ComboBox()
        self.rules = ComboBox()
        self.path_details = label("", "muted", True)
        self.rule_details = label("", "muted", True)
        form = QFormLayout()
        form.addRow("默认文件下载路径", self.default_path)
        body.addLayout(form)
        for title, choices, detail, key in (
            ("常用保存路径", self.paths, self.path_details, "savedPaths"),
            ("按后缀自定义保存路径", self.rules, self.rule_details, "suffixRules"),
        ):
            body.addWidget(label(title, "sectionTitle"))
            choices.setAccessibleName(title)
            body.addWidget(choices)
            body.addWidget(detail)
            row = QHBoxLayout()
            row.addWidget(self.edit_button("新增", lambda _, k=key: self.edit_download_row(k)))
            row.addWidget(self.edit_button("编辑", lambda _, k=key: self.edit_download_row(k, current=True)))
            row.addWidget(self.edit_button("删除", lambda _, k=key: self.delete_download_row(k)))
            row.addStretch()
            body.addLayout(row)
        self.paths.currentIndexChanged.connect(self.download_details)
        self.rules.currentIndexChanged.connect(self.download_details)
        self.default_path.currentIndexChanged.connect(self.set_default_path)
        return pane

    def set_default_path(self):
        if self.editing == DOWNLOAD:
            self.draft["savedPathId"] = self.default_path.currentData()

    def reload_download_settings(self, settings):
        for combo, key in ((self.default_path, "savedPaths"), (self.paths, "savedPaths"),
                           (self.rules, "suffixRules")):
            previous = settings.get("savedPathId") if combo is self.default_path else combo.currentData()
            combo.blockSignals(True)
            combo.clear()
            if combo is self.default_path:
                combo.addItem("跟随影音默认目录", None)
            for row in settings.get(key):
                combo.addItem(row["name"], row["id"])
            combo.setCurrentIndex(max(0, combo.findData(previous)))
            combo.blockSignals(False)
        self.render_download_details(settings)

    def download_details(self, *_):
        settings = self.draft if self.editing == DOWNLOAD else self.saved_values(DOWNLOAD)
        self.render_download_details(settings)

    def render_download_details(self, settings):
        paths = {p["id"]: p for p in settings.get("savedPaths")}
        path = paths.get(self.paths.currentData())
        self.path_details.setText(path["path"] if path else "还没有收藏目录。")
        rule = next((r for r in settings.get("suffixRules") if r["id"] == self.rules.currentData()), None)
        if rule:
            target = rule["targetPath"]
            base = paths[target]["name"] if target in paths else target or "默认文件下载路径"
            folder = base + (f' / {rule["subfolder"]}' if rule["subfolder"] else "")
            prefixes = "未匹配后缀" if "*" in rule["extensions"] else "、".join(rule["extensions"])
            self.rule_details.setText(f"{prefixes} → {folder}")
        else:
            self.rule_details.setText("尚未配置后缀规则。")

    def edit_download_row(self, key, current=False):
        settings = self.draft
        favorite = key == "savedPaths"
        entries = settings.get(key)
        combo = self.paths if favorite else self.rules
        old = next((r for r in entries if r["id"] == combo.currentData()), None) if current else None
        if current and old is None:
            return
        paths = settings.get("savedPaths")
        dialog = QDialog(self)
        dialog.setWindowTitle("常用保存路径" if favorite else "后缀规则")
        dialog.resize(500, 220)
        body = QVBoxLayout(dialog)
        form = QFormLayout()
        body.addLayout(form)
        name = QLineEdit(old["name"] if old else "")
        form.addRow("名称", name)
        target = QLineEdit()
        if not favorite:
            extensions = QLineEdit(", ".join(old["extensions"]) if old else "")
            extensions.setPlaceholderText("例如 zip, 7z，或 * 匹配其他")
            form.addRow("文件后缀", extensions)
            base = ComboBox()
            base.addItem("默认文件下载路径", "")
            for path in paths:
                base.addItem(path["name"], path["id"])
            base.addItem("指定绝对目录", None)
            previous = old["targetPath"] if old else ""
            index = base.findData(previous)
            base.setCurrentIndex(index if index >= 0 else base.count() - 1)
            target.setText(previous if index < 0 else "")
            form.addRow("目标位置", base)
            subfolder = QLineEdit(old["subfolder"] if old else "")
            form.addRow("目标子目录（选填）", subfolder)
        elif old:
            target.setText(old["path"])
        browse = button("浏览", lambda: self.choose_download_folder(dialog, target))
        target_row = QHBoxLayout()
        target_row.addWidget(target)
        target_row.addWidget(browse)
        form.addRow("绝对目录", target_row)
        if not favorite:
            def target_state():
                target.setEnabled(base.currentData() is None)
                browse.setEnabled(target.isEnabled())
            base.currentIndexChanged.connect(target_state)
            target_state()
        error = label("", "muted", True)
        body.addWidget(error)
        row = QHBoxLayout()
        body.addLayout(row)

        def submit():
            row_id = old["id"] if old else uid()
            try:
                display = name.text().strip()
                if not display:
                    raise ValueError("请输入名称。")
                value = {"id": row_id, "name": display}
                if favorite or base.currentData() is None:
                    path = Path(target.text().strip())
                    if not path.is_absolute():
                        raise ValueError("请填写绝对目录或使用「浏览」。")
                    path_value = str(path.resolve())
                else:
                    path_value = base.currentData()
                if favorite:
                    value["path"] = path_value
                else:
                    suffixes = list(dict.fromkeys(s.lstrip(".") for s in
                        re.split(r"[,，\s]+", extensions.text().strip().lower()) if s))
                    if not suffixes or any(not re.fullmatch(r"\*|[\w+-]+", ext) for ext in suffixes):
                        raise ValueError("请输入用逗号分隔的后缀。")
                    child = subfolder.text().strip()
                    relative_folder(child)
                    value.update(extensions=suffixes, targetPath=path_value, subfolder=child)
            except (OSError, ValueError) as exc:
                error.setText(str(exc))
                return
            updated = [value if r["id"] == row_id else r for r in entries] if old else [*entries, value]
            self.draft[key] = updated
            self.reload_download_settings(self.draft)
            combo.setCurrentIndex(combo.findData(row_id))
            dialog.accept()

        row.addStretch()
        row.addWidget(button("取消", dialog.reject))
        row.addWidget(button("确定", submit, "primary"))
        dialog.exec()

    @staticmethod
    def choose_download_folder(dialog, target):
        selected = files(dialog, "选择下载目录", "", directory=True)
        if selected:
            target.setText(selected[0])

    def delete_download_row(self, key):
        settings = self.draft
        favorite = key == "savedPaths"
        selected = (self.paths if favorite else self.rules).currentData()
        entries = settings.get(key)
        old = next((r for r in entries if r["id"] == selected), None)
        if old is None:
            return
        changes = {key: [r for r in entries if r["id"] != selected]}
        if favorite:
            changes["suffixRules"] = [r | {"targetPath": old["path"]} if r["targetPath"] == selected else r
                                      for r in settings.get("suffixRules")]
            if settings.get("savedPathId") == selected:
                changes["savedPathId"] = None
        self.draft.update(changes)
        self.reload_download_settings(self.draft)

    def pick(self):
        result = files(self, "选择作品保存目录", "", directory=True)
        if result:
            self.draft["destination"] = result[0]
            self.folder.setText(result[0])

    def proxy_state(self):
        self.address.setEnabled(self.editing == NETWORK and self.mode.currentData() == "manual")

    def save_network(self):
        mode, address = self.mode.currentData(), self.address.text().strip()
        if mode != self.original["proxyMode"] or mode == "manual" and address != self.original["proxyAddress"]:
            try:
                self.ctrl.set_proxy(mode, address)
            except (MediaError, ValueError) as exc:
                raise ValueError("代理地址无效，请检查协议、地址和端口。") from exc
            self.original.update(self.saved_values(NETWORK))
            self.address.setText(self.original["proxyAddress"])
        if self.cookie_action:
            name, args = self.cookie_action
            try:
                self.ctrl.command(name, *args)
            except (MediaError, ValueError) as exc:
                raise ValueError("凭证文本无效，请选择包含 X 登录记录的标准凭证文件。") from exc
            self.cookie_action = None
            self.refresh_cookies()

    def test(self):
        try:
            self.ctrl.test_connection()
            self.result.setText("正在尝试连接推特……")
            self.test_button.setEnabled(False)
        except Exception:
            self.result.setText("无法开始测试，请稍后重试。")

    def test_result(self, result):
        self.test_button.setEnabled(True)
        text = result["message"]
        if result.get("medianMs") is not None:
            text += f" 典型响应耗时 {result['medianMs']:.0f} 毫秒。"
        self.result.setText(text)

    def refresh_cookies(self):
        try:
            self.cookie_rows = self.ctrl.cookies()
        except Exception:
            self.cookie_rows = None
        self.render_cookies()
        self.update_cookie_controls()

    def render_cookies(self):
        rows = self.cookie_rows
        if rows is None:
            text = "无法读取凭证，请重新导入，或点击清空。"
        elif rows:
            text = "已保存 " + "、".join(f"{host}（{count} 条）" for host, count in sorted(rows.items()))
        else:
            text = "尚未保存推特登录凭证。"
        if self.cookie_action:
            text += " · 凭证更改待确认"
        if self.browser_busy and not self.browser_discarded:
            text += " · 正在读取所选浏览器……"
        self.cookie_status.setText(text)

    def update_cookie_controls(self):
        editing = self.editing == NETWORK and not self.browser_busy
        self.export_button.setEnabled(bool(self.cookie_rows))
        self.clear_button.setEnabled(editing and (self.cookie_rows != {} or self.cookie_action is not None))
        self.import_button.setEnabled(editing)
        self.browser_button.setEnabled(editing)

    def import_file(self):
        result = files(self, "导入登录凭证文本", "凭证文本 (*.txt);;所有文件 (*)")
        if result:
            try:
                self.stage_cookie_text(self.ctrl.read_cookie_file(result[0]))
            except (MediaError, OSError, ValueError):
                message(self, "无法导入凭证", "请选择含推特登录记录的标准凭证文本，并确认它仍有效。")

    def stage_cookie_text(self, text):
        if not len(parse_cookies(text, ["x.com", "twitter.com"])):
            raise ValueError("未找到可用的 X 登录凭证。")
        self.cookie_action = ("import_cookies", (text,))
        self.render_cookies()
        self.update_cookie_controls()

    def export_file(self):
        default_path = str(Path(self.ctrl.preferences.get("destination")) / "x-cookies.txt")
        target, _ = QFileDialog.getSaveFileName(
              self, "导出推特登录凭证给手机用", default_path, "凭证文本 (*.txt)",
              options=QFileDialog.Option.DontUseNativeDialog)
        if not target:
            return
        try:
            if not self.ctrl.command("export_cookies", target):
                message(self, "尚未保存凭证", "请先导入或从本机浏览器读取推特登录凭证。")
                return
            message(self, "导出完成", f"已导出到：\n{target}\n\n传到手机后在手机端「设置 → 导入登录信息」选择此文件即可。用完建议删掉明文临时文件以保护账号安全。")
        except OSError:
            message(self, "导出失败", "无法写入所选位置，请换一个可写入的文件夹再试。")

    def clear(self):
        self.cookie_action = ("clear_cookies", ()) if self.cookie_rows != {} else None
        self.render_cookies()
        self.update_cookie_controls()

    def import_browser(self):
        choice = self.browser.currentData()
        self.browser_busy = True
        self.browser_discarded = False
        self.render_cookies()
        self.update_locks()

        def read():
            try:
                from yt_dlp import YoutubeDL
                with YoutubeDL({"cookiesfrombrowser": (choice,), "logger": SilentLogger()},
                               auto_init=False) as ydl:
                    lines = ["# Netscape HTTP Cookie File"]
                    for entry in ydl.cookiejar:
                        domain = entry.domain.lstrip(".")
                        if domain not in ("x.com", "twitter.com") and not domain.endswith((".x.com", ".twitter.com")):
                            continue
                        expiry = str(max(0, int(entry.expires)) if entry.expires else 0)
                        path = entry.path or "/"
                        if any(ord(ch) < 32 or ord(ch) == 127 or ch == ";" for ch in path + (entry.value or "")):
                            continue
                        lines.append("\t".join((entry.domain, "TRUE" if entry.domain.startswith(".") else "FALSE",
                            path, "TRUE" if entry.secure else "FALSE", expiry,
                            entry.name, entry.value or "")))
                self.browser_result.emit("\n".join(lines))
            except Exception:
                self.browser_result.emit(None)

        threading.Thread(target=read, daemon=True).start()

    def browser_finished(self, text):
        self.browser_busy = False
        self.render_cookies()
        self.update_locks()
        if self.browser_discarded or self.editing != NETWORK:
            return
        try:
            self.stage_cookie_text(text or "")
        except (MediaError, ValueError, OSError):
            self.bars[NETWORK][0].setText("无法读取浏览器凭证。请确认浏览器已登录 X 并关闭后重试。")
