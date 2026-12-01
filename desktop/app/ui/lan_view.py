import math
import threading
import time
from urllib.parse import urlencode

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QImage, QPainter, QPixmap
from PySide6.QtWidgets import QCheckBox, QComboBox, QHBoxLayout, QSpinBox, QVBoxLayout, QWidget

from ..config import FROZEN
from ..lan.server import private_networks
from .common import button, card, label, message, page


class LanView(QWidget):
    addresses_ready = Signal(list)
    start_failed = Signal(str)

    def __init__(self, controller):
        super().__init__()
        self.ctrl = controller
        self.deadline, self.busy = 0, False
        pane, layout = page("手机联动", "让手机把下载任务交给电脑，或把电脑上的成品保存到手机。")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(pane)
        tools, form = card()
        self.switch = QCheckBox("允许同一无线网下的安卓手机连接")
        self.switch.setProperty("role", "sectionTitle")
        self.switch.clicked.connect(self.toggle)
        form.addWidget(self.switch)
        form.addWidget(label("仅在可信家庭网络开启。配对码、连接凭证和视频会以明文在局域网内传输。", "warning", True))
        row = QHBoxLayout()
        self.host = QComboBox()
        self.host.setAccessibleName("电脑的局域网地址")
        self.port = QSpinBox()
        self.port.setRange(1024, 65535)
        self.port.setValue(controller.settings.get("lanPort"))
        self.port.setAccessibleName("连接端口")
        row.addWidget(label("电脑地址"))
        row.addWidget(self.host, 1)
        row.addWidget(label("端口"))
        row.addWidget(self.port)
        row.addWidget(button("刷新地址", self.load_addresses))
        form.addLayout(row)
        self.status = label("手机连接已关闭。", "muted", True)
        form.addWidget(self.status)
        self.issue_button = button("显示配对码", self.issue, "primary")
        form.addWidget(self.issue_button, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(tools)

        self.pair_card, pairing = card()
        row = QHBoxLayout()
        self.qr = label("")
        self.qr.setAccessibleName("手机配对二维码")
        row.addWidget(self.qr)
        box = QVBoxLayout()
        box.addWidget(label("请用手机扫描二维码，或输入下面的配对码。", "muted", True))
        self.code = label("", "pairCode")
        box.addWidget(self.code)
        self.countdown = label("", "muted")
        box.addWidget(self.countdown)
        row.addLayout(box, 1)
        pairing.addLayout(row)
        layout.addWidget(self.pair_card)

        devices, device_layout = card()
        device_layout.addWidget(label("已授权手机", "sectionTitle"))
        self.devices = QVBoxLayout()
        device_layout.addLayout(self.devices)
        layout.addWidget(devices)
        layout.addStretch()
        self.signature = None
        self.timer = QTimer(self, interval=500)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        self.addresses_ready.connect(self.addresses)
        self.start_failed.connect(self.failed)
        controller.lan_changed.connect(self.changed)
        self.refresh()

    def showEvent(self, event):
        super().showEvent(event)
        if not self.host.count():
            self.load_addresses()

    def load_addresses(self):
        if not self.ctrl.lan.running() and not self.busy:
            threading.Thread(target=lambda: self.addresses_ready.emit(private_networks()), daemon=True).start()

    def addresses(self, rows):
        selected = self.host.currentText() or self.ctrl.settings.get("lanHost")
        self.host.clear()
        for network in rows:
            self.host.addItem(network.address, network)
        index = self.host.findText(selected)
        if index >= 0:
            self.host.setCurrentIndex(index)
        if not rows:
            self.status.setText("未找到专用家庭网络地址。请在系统网络设置中检查当前连接。")

    def toggle(self, enabled):
        if not enabled:
            self.ctrl.lan.stop()
            self.refresh()
            return
        network, port = self.host.currentData(), self.port.value()
        if network is None:
            self.switch.setChecked(False)
            self.status.setText("请先刷新地址并选择电脑所在的家庭网络。")
            return
        self.busy = True
        self.switch.setEnabled(False)
        self.status.setText("正在检查网络并启动连接……")

        def start():
            try:
                self.ctrl.settings.update(lanHost=network.address, lanPort=port)
                self.ctrl.lan.start(network, port)
            except OSError:
                self.start_failed.emit("这个端口无法使用，请换一个端口后再试。")
            except Exception:
                self.start_failed.emit("无法开启手机连接，请确认电脑在专用家庭网络中，再检查本机工具。")

        threading.Thread(target=start, daemon=True).start()

    def changed(self):
        self.busy = False
        self.switch.setEnabled(True)
        self.refresh()
        self.status.setText("手机连接已开启。" if self.ctrl.lan.running() else "手机连接已关闭。")

    def failed(self, text):
        self.changed()
        self.status.setText(text)

    def issue(self):
        try:
            import qrcode
            server = self.ctrl.lan
            if not server.running():
                return
            code, self.deadline = self.ctrl.pairing.issue()
            text = "shiying://pair?" + urlencode({"v": 1, "host": server.network.address,
                                                 "port": server.port, "code": code})
            code_matrix = qrcode.QRCode(border=4)
            code_matrix.add_data(text)
            code_matrix.make()
            matrix = code_matrix.get_matrix()
            pixels = 4
            edge = len(matrix) * pixels
            image = QImage(edge, edge, QImage.Format.Format_RGB32)
            image.fill(Qt.GlobalColor.white)
            painter = QPainter(image)
            for y, row in enumerate(matrix):
                for x, dark in enumerate(row):
                    if dark:
                        painter.fillRect(x * pixels, y * pixels, pixels, pixels, Qt.GlobalColor.black)
            painter.end()
            self.qr.setPixmap(QPixmap.fromImage(image))
            self.code.setText(code)
            self.refresh()
        except Exception:
            self.ctrl.pairing.reset()
            hint = ("请关闭手机连接后重新打开。如果仍然失败，请重新解压便携包。" if FROZEN
                    else "请关闭手机连接后重新打开，或在设置中修复本机工具。")
            message(self, "无法显示配对码", hint)

    def refresh(self):
        running = self.ctrl.lan.running()
        if not self.busy:
            self.switch.setChecked(running)
        self.host.setEnabled(not self.busy and not running)
        self.port.setEnabled(not self.busy and not running)
        self.issue_button.setEnabled(running)
        with self.ctrl.pairing.lock:
            valid = running and bool(self.ctrl.pairing.code) and self.ctrl.pairing.attempts < 5
        remaining = math.ceil(self.deadline - time.monotonic())
        self.pair_card.setVisible(valid and remaining > 0)
        self.countdown.setText(f"还剩 {max(0, remaining)} 秒")
        rows = self.ctrl.pairing.devices()
        signature = [r["id"] for r in rows]
        if signature == self.signature:
            return
        self.signature = signature
        while self.devices.count():
            self.devices.takeAt(0).widget().deleteLater()
        if not rows:
            self.devices.addWidget(label("还没有已授权的手机。", "muted"))
        for row in rows:
            pane, layout = card()
            line = QHBoxLayout()
            line.addWidget(label(row["name"], wrap=True), 1)
            line.addWidget(button("撤销连接", lambda _, d=row["id"]: self.revoke(d)))
            layout.addLayout(line)
            self.devices.addWidget(pane)
    
    def revoke(self, device):
        self.ctrl.pairing.revoke(device)
        self.refresh()
