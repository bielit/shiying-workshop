from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (QApplication, QCheckBox, QFrame, QHBoxLayout, QLabel, QMainWindow, QMenu,
                               QMessageBox, QStackedWidget, QSystemTrayIcon, QVBoxLayout, QWidget)
from shared.engine.runtime_paths import bundled

from ..config import windows_dark_taskbar
from ..repository import ACTIVE, READY
from .common import button, label, message
from .convert import ConvertView
from .lan_view import LanView
from .library import Library
from .preview import Preview
from .queue import QueueView
from .settings import MODES, TORRENT, SettingsView

NAVIGATION = (("首页抓取", "download"), ("格式转换", "convert"), ("任务队列", "queue"),
              ("成品库", "folder"), ("手机联动", "phone"), ("设置", "settings"))
HOME, CONVERT, QUEUE, LIBRARY, LAN, SETTINGS = range(len(NAVIGATION))


class Window(QMainWindow):
    def __init__(self, controller):
        super().__init__()
        self.ctrl = controller
        self.repair = False
        self.exiting = False
        self.tray = None
        self.setWindowTitle("直存")
        self.resize(1110, 820)
        self.setMinimumSize(795, 610)
        main = QWidget()
        shell = QHBoxLayout(main)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        rail = QFrame()
        rail.setObjectName("rail")
        rail.setFixedWidth(196)
        nav = QVBoxLayout(rail)
        nav.setContentsMargins(13, 24, 13, 16)
        nav.setSpacing(5)
        brand = QHBoxLayout()
        brand.setContentsMargins(5, 0, 0, 0)
        brand.setSpacing(9)
        mark = QLabel()
        logo = QIcon(str(bundled("desktop/app/ui/app_icon.ico")))
        self.setWindowIcon(logo)
        mark.setPixmap(logo.pixmap(QSize(32, 32), self.devicePixelRatioF()))
        brand.addWidget(mark, 0, Qt.AlignmentFlag.AlignTop)
        title = QVBoxLayout()
        title.setSpacing(3)
        title.addWidget(label("直存", "brand"))
        title.addWidget(label("v" + controller.snapshot["product"]["version"], "version"),
                        0, Qt.AlignmentFlag.AlignLeft)
        brand.addLayout(title, 1)
        nav.addLayout(brand)
        nav.addSpacing(19)
        shell.addWidget(rail)
        self.stack = QStackedWidget()
        self._pages = {}
        self._factories = (
            lambda: Preview(controller, self.locate_torrent),
            lambda: ConvertView(controller),
            lambda: QueueView(controller, self.reopen_parse, self.open_asset, self.open_torrent_collection),
            lambda: Library(controller, self.reconvert, self.redownload),
            lambda: LanView(controller),
            lambda: SettingsView(controller, self.repair_tools),
        )
        self.buttons = []
        for index, (name, image) in enumerate(NAVIGATION):
            self.stack.addWidget(QWidget())
            item = button(name, lambda _, i=index: self.navigate(i), "nav", icon=image)
            item.setCheckable(True)
            self.buttons.append(item)
            nav.addWidget(item)
        nav.addStretch()
        shell.addWidget(self.stack, 1)
        self.setCentralWidget(main)
        self.status = label("", "status")
        self.statusBar().addPermanentWidget(self.status, 1)
        self.timer = QTimer(self, interval=1000)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        controller.changed.connect(self.refresh)
        controller.availability.connect(self.refresh)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = QSystemTrayIcon(self)
            self._tray_icons = {
                True: QIcon(str(bundled("desktop/app/ui/tray_dark.png"))),
                False: QIcon(str(bundled("desktop/app/ui/tray_light.png"))),
            }
            self._tray_on_light = None
            self.refresh_tray_icon()
            self._tray_timer = QTimer(self, interval=1500)
            self._tray_timer.timeout.connect(self.refresh_tray_icon)
            self._tray_timer.start()
            self.tray.setToolTip("直存")
            menu = QMenu(self)
            menu.addAction("打开直存", self.activate)
            menu.addAction("退出托盘，保留后台引擎", self.quit_gui)
            menu.addAction("退出并停止后台引擎", self.stop_from_tray)
            self.tray.setContextMenu(menu)
            self.tray.activated.connect(self.tray_activated)
            self.tray.show()
            QApplication.instance().setQuitOnLastWindowClosed(False)
        self.navigate(0)
        controller.restore_home()
        self.refresh()

    def refresh_tray_icon(self):
        on_light = windows_dark_taskbar() is False
        if on_light != self._tray_on_light:
            self.tray.setIcon(self._tray_icons[on_light])
            self._tray_on_light = on_light

    def _page(self, index):
        if index not in self._pages:
            widget = self._factories[index]()
            placeholder = self.stack.widget(index)
            self.stack.insertWidget(index, widget)
            self.stack.removeWidget(placeholder)
            placeholder.deleteLater()
            self._pages[index] = widget
        return self._pages[index]

    @property
    def preview(self):
        return self._page(HOME)

    @property
    def convert(self):
        return self._page(CONVERT)

    @property
    def queue(self):
        return self._page(QUEUE)

    @property
    def library(self):
        return self._page(LIBRARY)

    @property
    def lan(self):
        return self._page(LAN)

    @property
    def settings(self):
        return self._page(SETTINGS)

    def active_count(self):
        regular = sum(row["state"] in ACTIVE + READY for row in self.ctrl.jobs())
        torrents = sum(row["contentState"] == "publishing" or (row["userIntent"] == "run" and
                       (row["contentState"] in ("metadata", "queued", "downloading") or row["shareState"] == "seeding"))
                       for row in self.ctrl.torrent_jobs())
        return regular + torrents

    def refresh(self, *_):
        mode = MODES[self.ctrl.preferences.get("proxyMode")]
        self.status.setText(self.ctrl.status or f"{mode}   ·   {self.active_count()} 个进行中任务")

    def navigate(self, index):
        if self.stack.currentIndex() == LAN and index != LAN:
            self.lan.leave()
        self.stack.setCurrentWidget(self._page(index))
        for i, item in enumerate(self.buttons):
            item.setChecked(i == index)
        if index == LAN:
            self.lan.enter()

    def open_asset(self, category, asset):
        self.navigate(LIBRARY)
        if not self.library.locate(category, asset):
            message(self, "找不到成品", "该成品记录可能已经移除。")

    def locate_torrent(self, task_id):
        self.navigate(QUEUE)
        self.queue.locate_torrent(task_id)

    def open_torrent_settings(self):
        self.navigate(SETTINGS)
        self.settings.tabs.setCurrentIndex(TORRENT)

    def open_torrent_collection(self, task_id):
        row = next((row for row in self.ctrl.torrent_collections() if row["taskId"] == task_id), None)
        if row is not None:
            self.navigate(LIBRARY)
            if self.library.locate_collection(row["id"]):
                return
        message(self, "找不到磁力合集", "请确认成品已保存，或在成品库查看。")

    def reopen_parse(self, source):
        if self.ctrl.reopen_parse(source):
            self.navigate(0)
            self.preview.reveal_source(source)
        else:
            message(self, "解析记录已移除", "可以在首页粘贴原链接重新解析。")

    def redownload(self, url):
        self.navigate(0)
        self.preview.open_file_link(url)

    def reconvert(self, path):
        self.navigate(CONVERT)
        self.convert.add_paths([path])

    def activate(self):
        if self.isMinimized():
            self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        if self.stack.currentIndex() == LAN:
            self.lan.enter()
        self.raise_()
        self.activateWindow()
        self.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.activate()

    def repair_tools(self):
        if self.active_count() or self.ctrl.torrent_tools().get("installing"):
            message(self, "本机工具正在使用", "请先在任务队列暂停进行中的任务，再修复本机工具。")
            return
        box = QMessageBox(self)
        box.setWindowTitle("修复本机工具")
        box.setText("修复会关闭窗口并重新准备本机工具，完成后会自动打开。")
        go = box.addButton("修复并重新打开", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() == go and self.stop_engine(idle_only=True):
            self.repair = True
            self.quit_gui()

    def stop_engine(self, *, idle_only=False):
        try:
            self.ctrl.stop_engine(idle_only=idle_only)
            return True
        except OSError as exc:
            message(self, "后台引擎未停止", str(exc))
            return False

    def stop_from_tray(self):
        if self.stop_engine():
            self.quit_gui()

    def quit_gui(self):
        self.exiting = True
        if self.tray:
            self.tray.hide()
        self.close()
        QTimer.singleShot(0, QApplication.instance().quit)

    def closeEvent(self, event):
        if self.exiting:
            event.accept()
            return
        mode = "background" if self.ctrl.status else self.ctrl.preferences.get("closeMode")
        remember = False
        if mode == "ask":
            box = QMessageBox(self)
            box.setWindowTitle("关闭直存")
            box.setText(f"当前有 {self.active_count()} 个进行中任务。停止后台引擎时，正在运行的任务会暂停。")
            stop = box.addButton("退出程序并停止后台引擎", QMessageBox.ButtonRole.AcceptRole)
            background = box.addButton("仅关闭窗口，引擎留在后台继续接单", QMessageBox.ButtonRole.ActionRole)
            cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
            choice = QCheckBox("记住我的选择")
            box.setCheckBox(choice)
            box.setDefaultButton(background)
            box.setEscapeButton(cancel)
            box.exec()
            if box.clickedButton() not in (stop, background):
                event.ignore()
                return
            mode = "stop" if box.clickedButton() == stop else "background"
            remember = choice.isChecked()
        if remember:
            try:
                self.ctrl.preferences.update(closeMode=mode)
            except OSError:
                message(self, "关闭偏好未保存", "请检查本机设置文件是否可写。")
        if mode == "stop" and not self.stop_engine():
            event.ignore()
            return
        if mode == "background" and self.tray:
            if self.stack.currentIndex() == LAN:
                self.lan.leave()
            self.hide()
            event.ignore()
            return
        self.exiting = True
        if self.tray:
            self.tray.hide()
        event.accept()
        QTimer.singleShot(0, QApplication.instance().quit)
