from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QDialog, QHBoxLayout, QProgressBar, QVBoxLayout

from shared.engine.errors import MediaError

from ..repository import Conflict
from .common import button, label


def media_state(controller):
    return controller.snapshot.get("mediaTools") or {"ready": controller.snapshot.get("toolsReady", False)}


def update_progress(progress, state):
    percent = state.get("percent")
    progress.setRange(0, 100 if percent is not None else 0)
    if percent is not None:
        progress.setValue(percent)
    progress.setVisible(bool(state.get("installing")))


class MediaToolsDialog(QDialog):
    def __init__(self, parent, controller):
        super().__init__(parent)
        self.ctrl = controller
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("安装音视频扩展包")
        self.setMinimumWidth(420)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(12)
        layout.addWidget(label("安装音视频扩展包", "sectionTitle"))
        layout.addWidget(label("格式转换和音画合并需要此扩展包。只需下载一次（约 113 MB），安装后可离线使用。",
                               "muted", True))
        self.feedback = label("", "muted", True)
        layout.addWidget(self.feedback)
        self.progress = QProgressBar()
        self.progress.setAccessibleName("扩展包下载进度")
        self.progress.setTextVisible(False)
        layout.addWidget(self.progress)
        actions = QHBoxLayout()
        actions.addStretch()
        self.dismiss = button("暂不安装", self.dismiss_or_cancel)
        self.install = button("一键下载并安装", self.start, "primary", icon="download")
        actions.addWidget(self.dismiss)
        actions.addWidget(self.install)
        layout.addLayout(actions)
        controller.changed.connect(self.refresh)
        self.refresh()

    def start(self):
        self.run_command("media_tools_install")

    def run_command(self, name):
        try:
            self.ctrl.command(name)
        except (OSError, MediaError, Conflict, ValueError) as exc:
            self.feedback.setText(str(exc) or "暂时无法连接后台引擎，请重试。")
            self.feedback.show()
            self.install.setText("一键重试")

    def dismiss_or_cancel(self):
        if media_state(self.ctrl).get("installing"):
            self.run_command("media_tools_cancel")
        else:
            self.reject()

    def refresh(self):
        state = media_state(self.ctrl)
        if state["ready"] and not state.get("installing"):
            QTimer.singleShot(0, self, self.accept)
            return
        active = state.get("installing", False)
        stage = state.get("stage")
        self.install.setEnabled(not active)
        self.install.setText("一键重试" if stage in ("failed", "cancelled") else "一键下载并安装")
        self.dismiss.setText("取消安装" if active else "暂不安装")
        self.dismiss.setEnabled(stage not in ("commit", "cancelling"))
        text = state.get("error") or state.get("message") or ""
        if state.get("percent") is not None and stage == "download":
            text += f" {state['percent']}%"
        self.feedback.setText(text)
        self.feedback.setVisible(bool(text))
        update_progress(self.progress, state)


def guide_media(parent, controller, continuation=None):
    dialog = MediaToolsDialog(parent.window(), controller)
    if continuation:
        dialog.accepted.connect(lambda: QTimer.singleShot(0, parent, continuation))
    dialog.open()
    return dialog
