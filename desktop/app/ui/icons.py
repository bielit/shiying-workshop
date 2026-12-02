"""Theme-aware inline artwork for Qt widgets."""

from functools import lru_cache
from math import ceil

from PySide6.QtCore import QByteArray, QEvent, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QProxyStyle, QStyle


ART = {
    "download": '<path d="M12 3v12m-5-5 5 5 5-5M4 15v4a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-4"/>',
    "convert": '<path d="m16 3 4 4-4 4M4 7h16M8 21l-4-4 4-4m12 4H4"/>',
    "queue": '<rect x="4" y="3" width="16" height="18" rx="2"/><path d="M8 7h8M8 12h8m-8 5h5"/>',
    "folder": '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"/>',
    "phone": '<rect x="7" y="2.5" width="10" height="19" rx="2.5"/><path d="M10 6h4m-2 12h.01"/>',
    "settings": '<circle cx="12" cy="12" r="3"/><path d="M10 3h4l.6 2.4 1.6.9 2.4-.7 2 3.5-1.8 1.8v2.2l1.8 1.8-2 3.5-2.4-.7-1.6.9L14 21h-4l-.6-2.4-1.6-.9-2.4.7-2-3.5 1.8-1.8v-2.2L3.4 9.1l2-3.5 2.4.7 1.6-.9Z"/>',
    "clipboard": '<rect x="8" y="3" width="8" height="4" rx="1.5"/><path d="M8 5H6a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7a2 2 0 0 0-2-2h-2m-8 6h8m-8 4h5"/>',
    "link": '<path d="M10 14a4 4 0 0 0 6 0l3-3a4 4 0 0 0-6-6l-1.5 1.5m2.5 3.5a4 4 0 0 0-6 0l-3 3a4 4 0 0 0 6 6l1.5-1.5"/>',
    "bolt": '<path d="m13 2-9 12h7l-1 8 10-12h-7l1-8Z"/>',
    "file-add": '<path d="M13 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V10Zm0 0v7h7m-8 2v6m-3-3h6"/>',
    "upload": '<path d="M12 16V3m-5 5 5-5 5 5M4 15v4a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-4"/>',
    "search": '<circle cx="10.5" cy="10.5" r="5.5"/><path d="m15 15 5 5"/>',
    "folder-open": '<path d="M3 18V7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v2m-16 8h13a2 2 0 0 0 1.9-1.4l1.6-5a1 1 0 0 0-1-1.3H8a2 2 0 0 0-1.9 1.4Z"/>',
    "external": '<path d="M14 4h6v6m0-6-9 9m7 0v5a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h5"/>',
    "edit": '<path d="m14 6 4 4m-12 9-2 1 1-5L16 4a2.8 2.8 0 0 1 4 4L9 19Z"/>',
    "lock": '<rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3m-4 5v2"/>',
    "check": '<path d="m5 12 4.5 4.5L19 7"/>',
    "undo": '<path d="m8 5-5 5 5 5m-5-5h11a6 6 0 0 1 0 12"/>',
    "copy": '<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 4H6a2 2 0 0 0-2 2v10"/>',
    "pause": '<path d="M9 5v14m6-14v14"/>',
    "play": '<path d="m8 5 12 7-12 7Z"/>',
    "retry": '<path d="M20 7v5h-5m5 0a8 8 0 1 0-2 5.3"/>',
    "trash": '<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13m-8 4v5m4-5v5"/>',
    "stop": '<rect x="6" y="6" width="12" height="12" rx="2"/>',
    "media": '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="m10 9 5 3-5 3Z"/>',
    "qr": '<rect x="4" y="4" width="6" height="6" rx="1"/><rect x="14" y="4" width="6" height="6" rx="1"/>'
          '<rect x="4" y="14" width="6" height="6" rx="1"/><path d="M14 14h3v3m3-3v6h-6v-3"/>',
    "down": '<path d="m6 9 6 6 6-6"/>',
}

COLORS = {
    "light": {"normal": "#48556b", "accent": "#1d4ed8", "primary": "#ffffff", "danger": "#dc2626"},
    "dark": {"normal": "#bac4d6", "accent": "#9cc2ff", "primary": "#10213f", "danger": "#ff6b6b"},
}


def color(tone):
    app = QApplication.instance()
    theme = app.property("resolvedTheme") if app else None
    return COLORS[theme or "light"][tone]


def draw(painter, name, tint, rect):
    source = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
              f'stroke="{tint}" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">'
              f'{ART[name]}</svg>')
    QSvgRenderer(QByteArray(source.encode("ascii"))).render(painter, rect)


@lru_cache(maxsize=256)
def pixmap(name, tint, size, dpr=1.0):
    pixels = ceil(size * dpr)
    image = QPixmap(pixels, pixels)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    draw(painter, name, tint, QRectF(0, 0, pixels, pixels))
    painter.end()
    image.setDevicePixelRatio(dpr)
    return image


def icon(name, tint, size, dpr=1.0):
    result = QIcon()
    for scale in sorted({1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0, dpr}):
        result.addPixmap(pixmap(name, tint, size, scale))
    return result


def bind(target, name, *, size=16, tone="normal"):
    target.setProperty("svgIcon", name)
    target.setProperty("svgSize", size)
    target.setProperty("svgTone", tone)
    refresh(target)


def refresh(target):
    name = target.property("svgIcon")
    if not name:
        return
    size = target.property("svgSize")
    tint = color(target.property("svgTone"))
    widget = target if hasattr(target, "devicePixelRatioF") else target.parent()
    dpr = widget.devicePixelRatioF()
    if isinstance(target, QLabel):
        target.setPixmap(pixmap(name, tint, size, dpr))
    else:
        target.setIcon(icon(name, tint, size, dpr))
        if hasattr(target, "setIconSize"):
            target.setIconSize(QSize(size, size))


def refresh_all(app):
    for widget in app.allWidgets():
        refresh(widget)
        if isinstance(widget, QLineEdit):
            for action in widget.actions():
                refresh(action)


class IconLabel(QLabel):
    def __init__(self, name, size=40, tone="accent"):
        super().__init__()
        self.setFixedSize(size, size)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        bind(self, name, size=size, tone=tone)

    def event(self, event):
        if event.type() == QEvent.Type.DevicePixelRatioChange:
            refresh(self)
        return super().event(event)


class WorkshopStyle(QProxyStyle):
    """Paint vector marks without QSS image files or altered control behavior."""

    def __init__(self):
        super().__init__("Fusion")

    def pixelMetric(self, metric, option=None, widget=None):
        if metric in (QStyle.PixelMetric.PM_IndicatorWidth, QStyle.PixelMetric.PM_IndicatorHeight):
            return 16
        return super().pixelMetric(metric, option, widget)

    def drawPrimitive(self, element, option, painter, widget=None):
        if element in (QStyle.PrimitiveElement.PE_IndicatorCheckBox,
                       QStyle.PrimitiveElement.PE_IndicatorItemViewItemCheck):
            dark = QApplication.instance().property("resolvedTheme") == "dark"
            flags = QStyle.StateFlag
            checked = bool(option.state & (flags.State_On | flags.State_NoChange))
            enabled = bool(option.state & flags.State_Enabled)
            fill = ("#4f8cff" if dark else "#2563eb") if checked else ("#1a1c22" if dark else "#f9fafc")
            outline = fill if checked else ("#677286" if dark else "#78869c")
            rect = QRectF(option.rect).adjusted(0.5, 0.5, -0.5, -0.5)
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if not enabled:
                painter.setOpacity(0.48)
            painter.setPen(QPen(QColor(outline), 1))
            painter.setBrush(QColor(fill))
            painter.drawRoundedRect(rect, 4, 4)
            if option.state & flags.State_NoChange:
                painter.setPen(QPen(QColor("#ffffff"), 1.5))
                center = rect.center()
                painter.drawLine(center - QPointF(3, 0), center + QPointF(3, 0))
            elif checked:
                draw(painter, "check", "#ffffff", rect.adjusted(0.5, 0.5, -0.5, -0.5))
            painter.restore()
            return
        super().drawPrimitive(element, option, painter, widget)
