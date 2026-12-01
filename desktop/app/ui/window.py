import subprocess
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QMainWindow, QMessageBox, QStackedWidget, QVBoxLayout, QWidget)

from ..config import DESKTOP
from ..repository import ACTIVE, READY
from .common import button, label, message
from .lan_view import LanView
from .library import Library
from .preview import Preview
from .queue import QueueView
from .settings import MODES, SettingsView


class Window(QMainWindow):
    def __init__(self, controller):
        super().__init__()
        self.ctrl = controller
        self.repair = False
        self.setWindowTitle("拾影工坊")
        self.resize(1110, 820)
        self.setMinimumSize(795, 610)
        main = QWidget()
        shell = QHBoxLayout(main)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        rail = QFrame()
        rail.setObjectName("rail")
        rail.setFixedWidth(164)
        nav = QVBoxLayout(rail)
        nav.setContentsMargins(14, 24, 14, 16)
        nav.setSpacing(7)
        nav.addWidget(label("拾影工坊", "brand"))
        nav.addSpacing(20)
        shell.addWidget(rail)
        self.stack = QStackedWidget()
        self.preview = Preview(controller)
        self.lan = LanView(controller)
        views = (self.preview, QueueView(controller, self.reopen_parse), Library(controller, self.reconvert, self.redownload),
                 self.lan, SettingsView(controller, self.repair_tools))
        self.buttons = []
        for index, name in enumerate(("首页抓取", "任务队列", "成品库", "手机联动", "设置")):
            self.stack.addWidget(views[index])
            item = button(name, lambda _, i=index: self.navigate(i), "nav")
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
        self.navigate(0)
        self.refresh()

    def refresh(self):
        active = sum(row["state"] in ACTIVE + READY for row in self.ctrl.repo.snapshot())
        self.status.setText(f"{MODES[self.ctrl.settings.get('proxyMode')]}   ·   {active} 个进行中任务")

    def navigate(self, index):
        self.stack.setCurrentIndex(index)
        for i, item in enumerate(self.buttons):
            item.setChecked(i == index)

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
        self.navigate(0)
        self.preview.local([path])

    def activate(self):
        if self.isMinimized():
            self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()
        self.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def repair_tools(self):
        if any(row["state"] in ACTIVE + READY for row in self.ctrl.repo.snapshot()):
            message(self, "本机工具正在使用", "请先在任务队列暂停进行中的任务，再修复本机工具。")
            return
        box = QMessageBox(self)
        box.setWindowTitle("修复本机工具")
        box.setText("修复会关闭窗口并重新准备本机工具，完成后会自动打开。")
        go = box.addButton("修复并重新打开", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() == go:
            self.repair = True
            self.close()

    def closeEvent(self, event):
        busy = any(row["state"] in ACTIVE + READY for row in self.ctrl.repo.snapshot())
        if busy:
            box = QMessageBox(self)
            box.setWindowTitle("还有任务进行中")
            box.setText("退出前会停下当前任务，下次可在任务队列继续。")
            pause = box.addButton("暂停并退出", QMessageBox.ButtonRole.AcceptRole)
            box.addButton("继续运行", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(pause)
            box.exec()
            if box.clickedButton() != pause:
                event.ignore()
                return
        event.accept()
