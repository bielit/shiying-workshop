import math
import time
from urllib.parse import urlencode

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QImage, QPainter, QPixmap
from PySide6.QtWidgets import QCheckBox, QFrame, QHBoxLayout, QScrollArea, QSpinBox, QVBoxLayout, QWidget

from .common import ComboBox, EmptyState, button, card, label, page


class LanView(QWidget):
    loaded = Signal(int, str, object)

    def __init__(self, controller, *, idle_seconds=120):
        super().__init__()
        self.ctrl = controller
        self.active = False
        self.request = 0
        self.pending = False
        self.reload_needed = False
        self.state = None
        pane, layout = page("手机联动", "让手机把下载任务交给电脑，或把电脑上的成品保存到手机。")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(pane)
        outer.addWidget(scroll)
        self.loading = EmptyState("phone", "正在加载手机联动状态…", "正在读取电脑地址和已授权手机。")
        layout.addWidget(self.loading)
        self.retry = button("重新加载", self.load_addresses, "soft", icon="retry")
        self.loading.body.addWidget(self.retry, 0, Qt.AlignmentFlag.AlignHCenter)
        self.retry.hide()
        self.tools, form = card()
        self.switch = QCheckBox("允许同一无线网下的安卓手机连接")
        self.switch.setProperty("role", "sectionTitle")
        self.switch.clicked.connect(self.toggle)
        form.addWidget(self.switch)
        form.addWidget(label("仅在可信家庭网络开启。配对码、连接凭证和视频会以明文在局域网内传输。", "warning", True))
        row = QHBoxLayout()
        self.host = ComboBox()
        self.host.setAccessibleName("电脑的局域网地址")
        self.port = QSpinBox()
        self.port.setRange(1024, 65535)
        self.port.setValue(controller.preferences.get("lanPort"))
        self.port.setAccessibleName("连接端口")
        row.addWidget(label("电脑地址"))
        row.addWidget(self.host, 1)
        row.addWidget(label("端口"))
        row.addWidget(self.port)
        self.refresh_button = button("刷新地址", self.load_addresses, icon="retry")
        row.addWidget(self.refresh_button)
        form.addLayout(row)
        self.status = label("手机连接已关闭。", "muted", True)
        form.addWidget(self.status)
        self.issue_button = button("显示配对码", self.issue, "primary", icon="qr")
        form.addWidget(self.issue_button, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(self.tools)

        self.pair_card, pairing = card()
        row = QHBoxLayout()
        row.setSpacing(18)
        tray = QFrame()
        tray.setObjectName("qrTray")
        tray_layout = QVBoxLayout(tray)
        tray_layout.setContentsMargins(8, 8, 8, 8)
        self.qr = label("")
        self.qr.setObjectName("qrImage")
        self.qr.setAccessibleName("手机配对二维码")
        tray_layout.addWidget(self.qr, 0, Qt.AlignmentFlag.AlignCenter)
        row.addWidget(tray, 0, Qt.AlignmentFlag.AlignVCenter)
        box = QVBoxLayout()
        box.addWidget(label("请用手机扫描二维码，或输入下面的配对码。", "muted", True))
        self.code = label("", "pairCode")
        box.addWidget(self.code)
        self.countdown = label("", "muted")
        box.addWidget(self.countdown)
        row.addLayout(box, 1)
        pairing.addLayout(row)
        layout.addWidget(self.pair_card)

        self.device_card, device_layout = card()
        device_layout.addWidget(label("已授权手机", "sectionTitle"))
        self.devices = QVBoxLayout()
        device_layout.addLayout(self.devices)
        layout.addWidget(self.device_card)
        layout.addStretch()
        self.signature = None
        self.timer = QTimer(self, interval=500)
        self.timer.timeout.connect(self.refresh_countdown)
        self.idle = QTimer(self, interval=round(idle_seconds * 1000), singleShot=True)
        self.idle.timeout.connect(self.release)
        self.loaded.connect(self.receive, Qt.ConnectionType.QueuedConnection)
        controller.lan_changed.connect(self.changed)
        self.release()

    def enter(self):
        self.idle.stop()
        if self.active:
            return
        self.active = True
        self.timer.start()
        self.refresh_countdown()
        self.load_addresses()

    def leave(self):
        self.active = False
        self.request += 1
        self.pending = self.reload_needed = False
        self.timer.stop()
        self.idle.start()

    def release(self):
        if self.active:
            return
        self.state = None
        self.signature = None
        self.host.clear()
        self.port.setValue(self.ctrl.preferences.get("lanPort"))
        self.switch.setChecked(False)
        self.status.clear()
        self.qr.clear()
        self.code.clear()
        self.countdown.clear()
        self.clear_devices()
        for widget in (self.tools, self.device_card, self.pair_card, self.loading, self.retry):
            widget.hide()

    def load_addresses(self):
        if not self.active or self.pending:
            return
        self.retry.hide()
        if self.state is None:
            self.loading.setText("正在加载手机联动状态…")
            self.loading.description.show()
            self.loading.show()
        self.request_command("lan_page", prepare=self.prepare_page)

    def request_command(self, name, *args, prepare=None):
        self.request += 1
        request = self.request
        self.pending = True
        self.update_controls()
        future = self.ctrl.command_future(name, *args, prepare=prepare)
        future.add_done_callback(lambda result: self.loaded.emit(request, name, result))

    def receive(self, request, name, future):
        if not self.active or request != self.request:
            return
        self.pending = False
        try:
            result = future.result()
        except (OSError, ValueError) as error:
            self.show_load_error(name, str(error))
        else:
            if name == "lan_page":
                self.paint_page(*result)
            else:
                self.ctrl.apply_sync(result["sync"])
                self.reload_needed = False
                self.load_addresses()
                return
        self.update_controls()
        if self.reload_needed:
            self.reload_needed = False
            self.load_addresses()

    def show_load_error(self, name, reason):
        if self.state is None:
            self.loading.setText("无法读取手机联动状态，请检查后台引擎连接。")
            self.loading.description.hide()
            self.retry.show()
        else:
            self.switch.setChecked(self.state["running"])
            actions = {"lan_start": "开启手机连接", "lan_stop": "关闭手机连接",
                       "pair_issue": "签发配对码", "pair_revoke": "撤销连接"}
            self.status.setText("未能" + actions.get(name, "刷新手机联动状态") + "。 " + reason)

    def addresses(self, rows):
        selected = self.host.currentText() or self.ctrl.preferences.get("lanHost")
        self.host.clear()
        for network in rows:
            self.host.addItem(network["address"], network)
        index = self.host.findText(selected)
        if index >= 0:
            self.host.setCurrentIndex(index)

    def toggle(self, enabled):
        if not enabled:
            self.request_command("lan_stop")
            return
        network, port = self.host.currentData(), self.port.value()
        if network is None:
            self.switch.setChecked(False)
            self.status.setText("请先刷新地址并选择电脑所在的家庭网络。")
            return
        self.status.setText("正在检查网络并启动连接……")
        self.request_command("lan_start", network["address"], network["prefix"], port)

    def changed(self):
        if self.active:
            if self.pending:
                self.reload_needed = True
            else:
                self.load_addresses()

    def issue(self):
        self.request_command("pair_issue")

    @staticmethod
    def prepare_page(page_data):
        state, networks = page_data["state"], page_data["networks"]
        code = state["code"]
        if not code:
            return state, networks, None
        try:
            import qrcode
            text = "shiying://pair?" + urlencode(
                {"v": 1, "host": state["address"], "port": state["port"], "code": code})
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
        except Exception:
            image = None
        return state, networks, image

    def paint_page(self, state, networks, image):
        self.state = state
        self.loading.hide()
        self.tools.show()
        self.device_card.show()
        self.switch.setChecked(state["running"])
        if state["running"]:
            self.port.setValue(state["port"])
            self.host.clear()
            self.host.addItem(state["address"])
            self.status.setText("手机连接已开启。")
        else:
            self.addresses(networks)
            self.status.setText("手机连接已关闭。" if networks else "未找到专用家庭网络地址。请检查当前网络连接。")
        self.qr.clear()
        if image is not None:
            self.qr.setPixmap(QPixmap.fromImage(image))
        elif state["code"]:
            self.qr.setText("二维码不可用，请在手机上输入配对码。")
        self.code.setText(state["code"] or "")
        self.refresh_countdown()
        self.render_devices(state["devices"])

    def update_controls(self):
        state = self.state
        ready = state is not None and not self.pending
        running = bool(state and state["running"])
        self.switch.setEnabled(ready)
        self.host.setEnabled(ready and not running)
        self.port.setEnabled(ready and not running)
        self.refresh_button.setEnabled(ready and not running)
        self.issue_button.setEnabled(ready and running)
        self.device_card.setEnabled(ready)

    def refresh_countdown(self):
        state = self.state
        if state is None:
            return
        remaining = math.ceil(state["deadline"] - time.monotonic())
        self.pair_card.setVisible(bool(state["code"] and remaining > 0))
        if remaining > 0:
            self.countdown.setText(f"还剩 {remaining} 秒")
        else:
            self.qr.clear()
            self.code.clear()
            self.countdown.clear()

    def clear_devices(self):
        while self.devices.count():
            widget = self.devices.takeAt(0).widget()
            widget.hide()
            widget.deleteLater()

    def render_devices(self, rows):
        signature = [(r["id"], r["name"]) for r in rows]
        if signature == self.signature:
            return
        self.signature = signature
        self.clear_devices()
        if not rows:
            self.devices.addWidget(label("还没有已授权的手机。", "muted"))
        for row in rows:
            pane, layout = card()
            line = QHBoxLayout()
            line.addWidget(label(row["name"], wrap=True), 1)
            line.addWidget(button("撤销连接", lambda _, d=row["id"]: self.revoke(d), "undo", icon="undo"))
            layout.addLayout(line)
            self.devices.addWidget(pane)

    def revoke(self, device):
        self.request_command("pair_revoke", device)
