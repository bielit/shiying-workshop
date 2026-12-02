from pathlib import Path
import subprocess

from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, QUrl, Qt
from PySide6.QtGui import QAction, QDesktopServices, QPainter, QWheelEvent
from PySide6.QtWidgets import (QAbstractScrollArea, QApplication, QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFileDialog,
                               QFrame, QHBoxLayout, QLabel, QLineEdit, QSpinBox,
                               QMessageBox, QPlainTextEdit, QPushButton, QStyle, QStyleOptionComboBox,
                               QVBoxLayout, QWidget)

from .icons import IconLabel, bind, color, draw


def label(text, role=None, wrap=False):
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(wrap)
    if role:
        widget.setProperty("role", role)
    return widget


def button(text, action, role=None, *, icon=None):
    widget = QPushButton(text)
    if role:
        widget.setProperty("role", role)
    if icon:
        tone = {"primary": "primary", "soft": "accent", "undo": "danger"}.get(role, "normal")
        bind(widget, icon, size=18 if role == "nav" else 16, tone=tone)
    widget.clicked.connect(action)
    return widget


def add_search_icon(field):
    action = QAction(field)
    action.setEnabled(False)
    bind(action, "search")
    field.addAction(action, QLineEdit.ActionPosition.LeadingPosition)


class ComboBox(QComboBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        arrow = self.style().subControlRect(QStyle.ComplexControl.CC_ComboBox, option,
                                            QStyle.SubControl.SC_ComboBoxArrow, self)
        center = QRectF(arrow).center()
        painter = QPainter(self)
        if not self.isEnabled():
            painter.setOpacity(0.65)
        draw(painter, "down", color("normal"), QRectF(center.x() - 7, center.y() - 7, 14, 14))
        painter.end()


def style_property(widget, name, value):
    if widget.property(name) != value:
        widget.setProperty(name, value)
        widget.style().unpolish(widget)
        widget.style().polish(widget)
        widget.update()


def badge(text, tone="info"):
    widget = label(text, "badge")
    widget.setProperty("tone", tone)
    return widget


class EmptyState(QFrame):
    def __init__(self, icon, title, description=""):
        super().__init__()
        self.setObjectName("emptyState")
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(20, 24, 20, 24)
        self.body.setSpacing(8)
        self.body.addWidget(IconLabel(icon), 0, Qt.AlignmentFlag.AlignHCenter)
        self.title = label(title, "sectionTitle", True)
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.body.addWidget(self.title)
        if description:
            self.description = label(description, "muted", True)
            self.description.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.body.addWidget(self.description)

    def text(self):
        return self.title.text()

    def setText(self, text):
        self.title.setText(text)


def card():
    pane = QFrame()
    pane.setObjectName("card")
    layout = QVBoxLayout(pane)
    layout.setContentsMargins(18, 18, 18, 18)
    layout.setSpacing(10)
    return pane, layout


def page(title, description):
    pane = QWidget()
    layout = QVBoxLayout(pane)
    layout.setContentsMargins(24, 22, 24, 22)
    layout.setSpacing(14)
    heading = QVBoxLayout()
    heading.setSpacing(5)
    heading.addWidget(label(title, "pageTitle"))
    heading.addWidget(label(description, "muted", True))
    layout.addLayout(heading)
    return pane, layout


def message(parent, title, text):
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(text)
    box.addButton("知道了", QMessageBox.ButtonRole.AcceptRole)
    box.exec()


def confirm(parent, title, text, action):
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(text)
    accept = box.addButton(action, QMessageBox.ButtonRole.AcceptRole)
    cancel = box.addButton("返回", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(cancel)
    box.exec()
    return box.clickedButton() is accept


def show_diagnostic(parent, debug):
    stages = {"extract": "解析网页", "download": "下载", "probe": "检查媒体",
              "convert": "转格式", "publish": "保存", "ipc": "准备任务", "connection": "测试连接"}
    routes = {"direct": "直连", "system": "跟随系统", "manual": "手动代理"}
    cookies = {True: "已携带", False: "未携带"}.get(debug.get("hasCookies"), "未知")
    trace = "\n".join(debug.get("trace", ())) or "暂无记录"
    text = (
        f"处理阶段：{stages.get(debug.get('stage'), debug.get('stage') or '未知')}\n"
        f"网站：{debug.get('host') or '—'}\n"
        f"网络线路：{routes.get(debug.get('proxyMode'), '—')}\n"
        f"登录凭证：{cookies}\n\n"
        f"底层原始信息 [{debug.get('rawType') or '—'}]\n{debug.get('rawSummary') or '—'}\n\n"
        f"诊断步骤\n{trace}"
    )
    dialog = QDialog(parent)
    dialog.setWindowTitle("排查详情")
    dialog.resize(600, 410)
    layout = QVBoxLayout(dialog)
    body = QPlainTextEdit(text)
    body.setReadOnly(True)
    body.setAccessibleName("排查详情")
    layout.addWidget(body)
    controls = QHBoxLayout()
    controls.addStretch()
    def copy_details():
        QApplication.clipboard().setText(text)
        copy.setText("已复制")

    copy = button("一键复制", copy_details, icon="copy")
    controls.addWidget(copy)
    controls.addWidget(button("关闭", dialog.accept))
    layout.addLayout(controls)
    dialog.exec()


def files(parent, title, pattern, *, directory=False):
    dialog = QFileDialog(parent, title)
    dialog.setOption(QFileDialog.Option.DontUseNativeDialog)
    dialog.setFileMode(QFileDialog.FileMode.Directory if directory else QFileDialog.FileMode.ExistingFiles)
    if pattern:
        dialog.setNameFilter(pattern)
    dialog.setLabelText(QFileDialog.DialogLabel.LookIn, "当前位置")
    dialog.setLabelText(QFileDialog.DialogLabel.FileName, "名称")
    dialog.setLabelText(QFileDialog.DialogLabel.FileType, "文件类型")
    dialog.setLabelText(QFileDialog.DialogLabel.Accept, "选择")
    dialog.setLabelText(QFileDialog.DialogLabel.Reject, "取消")
    return dialog.selectedFiles() if dialog.exec() else []


def open_path(parent, value, *, select=False):
    try:
        path = Path(value).absolute()
        if not path.exists():
            raise OSError
        if select:
            subprocess.Popen(f'explorer.exe /select,"{path}"')
        elif not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            raise OSError
    except OSError:
        message(parent, "无法打开", "文件或文件夹找不到了，请检查是否被移动。")


def open_directory(parent, value):
    try:
        path = Path(value).absolute()
        path.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(["explorer.exe", str(path)])
    except OSError:
        message(parent, "无法打开目录", "请检查保存目录是否可访问。")


def open_with_system_chooser(parent, path):
    try:
        path = Path(path).absolute()
        if not path.is_file():
            raise OSError
        subprocess.Popen(["rundll32.exe", "shell32.dll,OpenAs_RunDLL", str(path)])
    except OSError:
        message(parent, "无法打开选择窗口", "请确认文件仍在原来的位置。")


def open_program(parent):
    result = files(parent, "选择本机程序", "Windows 程序 (*.exe)")
    return result[0] if result else ""


def valid_open_program(value):
    if not value:
        return False
    exe = Path(value)
    return exe.is_absolute() and exe.suffix.lower() == ".exe" and exe.is_file()


def open_with_default(parent, path, category, settings):
    mode = settings.get("openMode")
    if mode == "ask":
        open_with_system_chooser(parent, path)
        return
    exe = settings.get("openApps").get(category, "") if mode == "custom" else ""
    path = Path(path).absolute()
    if valid_open_program(exe) and path.is_file():
        try:
            subprocess.Popen([exe, str(path)])
            return
        except OSError:
            pass
    open_path(parent, path)


def pick_open_program(parent, path, category, settings, on_saved=None):
    path = Path(path).absolute()
    if not path.is_file():
        message(parent, "无法打开", "文件找不到了，请检查是否被移动。")
        return
    dialog = QDialog(parent)
    dialog.setWindowTitle("选择打开方式")
    layout = QVBoxLayout(dialog)
    layout.addWidget(label(path.name, "sectionTitle", True))

    def launch_system(action):
        dialog.accept()
        action(parent, path)

    layout.addWidget(button("系统默认应用", lambda: launch_system(open_path)))
    layout.addWidget(button("系统「打开方式」窗口", lambda: launch_system(open_with_system_chooser)))

    def launch(exe):
        if not valid_open_program(exe):
            message(dialog, "无法打开程序", "请选择仍可访问的 Windows 程序 (.exe)。")
            return
        try:
            subprocess.Popen([exe, str(path)])
        except OSError:
            message(dialog, "无法启动程序", "请选择其他应用打开这份文件。")
            return
        if remember.isChecked():
            try:
                settings.update(openMode="custom", openApps=settings.get("openApps") | {category: exe})
            except OSError:
                message(dialog, "无法保存默认打开方式", "请检查本机设置文件是否可写。")
            else:
                if on_saved:
                    on_saved()
        dialog.accept()

    saved = settings.get("openApps").get(category, "")
    if valid_open_program(saved):
        layout.addWidget(button("使用 " + Path(saved).name, lambda: launch(saved)))
    layout.addWidget(button("选择本机程序 (.exe)", lambda: launch(exe) if (exe := open_program(dialog)) else None))
    remember = QCheckBox("同时设为这类文件的默认打开方式")
    layout.addWidget(remember)
    layout.addWidget(label("勾选后，指定程序会成为此类文件的默认应用，并启用指定程序策略。", "muted", True))
    layout.addWidget(button("取消", dialog.reject))
    dialog.exec()


def size(value):
    if value is None:
        return "未知"
    for scale, unit in ((1024**3, "GB"), (1024**2, "MB"), (1024, "KB")):
        if value >= scale:
            amount = f"{value / scale:.1f}".removesuffix(".0")
            return f"{amount} {unit}"
    return f"{value} B"


def speed(value):
    return size(round(value)) + "/s" if value is not None else "未知"


class WheelGuard(QObject):
    controls = (QComboBox, QSpinBox, QDoubleSpinBox)

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind not in (QEvent.Type.MouseButtonPress, QEvent.Type.FocusOut, QEvent.Type.Wheel,
                        QEvent.Type.Hide, QEvent.Type.EnabledChange):
            return False
        control = watched.parentWidget() if isinstance(watched, QLineEdit) else watched
        if not isinstance(control, self.controls):
            return False
        if kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            control.setProperty("wheelArmed", True)
        elif kind == QEvent.Type.FocusOut:
            # The combo's own popup briefly holds keyboard focus on its behalf.
            popup = isinstance(control, QComboBox) and (
                event.reason() == Qt.FocusReason.PopupFocusReason or control.view().isVisible())
            if not popup:
                control.setProperty("wheelArmed", False)
        elif kind in (QEvent.Type.Hide, QEvent.Type.EnabledChange):
            control.setProperty("wheelArmed", False)
        elif kind == QEvent.Type.Wheel:
            if not (control.isEnabled() and control.hasFocus() and control.property("wheelArmed")):
                event.ignore()
                self.scroll_parent(control, event)
                return True
        return False

    @staticmethod
    def scroll_parent(control, event):
        parent = control.parentWidget()
        while parent is not None:
            if isinstance(parent, QAbstractScrollArea):
                viewport = parent.viewport()
                position = QPointF(viewport.mapFromGlobal(event.globalPosition().toPoint()))
                forwarded = QWheelEvent(position, event.globalPosition(), event.pixelDelta(), event.angleDelta(),
                                        event.buttons(), event.modifiers(), event.phase(), event.inverted(),
                                        event.source(), event.pointingDevice())
                QApplication.sendEvent(viewport, forwarded)
                if forwarded.isAccepted():
                    event.accept()
                    return
            parent = parent.parentWidget()


def install_wheel_guard():
    app = QApplication.instance()
    if app.findChild(WheelGuard) is None:
        app.installEventFilter(WheelGuard(app))


def duration(ms):
    if ms is None:
        return "时长未知"
    seconds = round(ms / 1000)
    mins, secs = divmod(max(seconds, 0), 60)
    hours, mins = divmod(mins, 60)
    return (f"{hours} 小时 " if hours else "") + (f"{mins} 分 " if mins else "") + f"{secs} 秒"
