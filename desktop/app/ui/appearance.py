from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QColor, QPalette

from shared.engine.runtime_paths import bundled

from ..config import windows_dark_theme


def apply_theme(app, mode):
    app.setProperty("themeMode", mode)
    update_theme(app)


def update_theme(app):
    mode = app.property("themeMode")
    hints = app.styleHints()
    system_dark = windows_dark_theme() if mode == "system" else None
    if mode == "system" and system_dark is None:
        scheme = Qt.ColorScheme.Unknown
        if hasattr(hints, "setColorScheme"):
            hints.setColorScheme(scheme)
        dark = hints.colorScheme() == Qt.ColorScheme.Dark
    else:
        dark = mode == "dark" or system_dark is True
        scheme = Qt.ColorScheme.Dark if dark else Qt.ColorScheme.Light
    resolved = "dark" if dark else "light"
    if app.property("resolvedTheme") == resolved and app.property("themeScheme") == scheme.value:
        return
    app.setProperty("resolvedTheme", resolved)
    app.setProperty("themeScheme", scheme.value)
    if hasattr(hints, "setColorScheme"):
        hints.setColorScheme(scheme)

    palette = app.style().standardPalette()
    colors = {
        "Window": ("#101711", "#eef3f6"),
        "WindowText": ("#e1eae1", "#172838"),
        "Base": ("#18211a", "#ffffff"),
        "AlternateBase": ("#222e25", "#f4f8fa"),
        "Text": ("#e1eae1", "#172838"),
        "Button": ("#26342a", "#ffffff"),
        "ButtonText": ("#e1eae1", "#172838"),
        "Mid": ("#74897b", "#82949f"),
        "Dark": ("#63786b", "#66808d"),
        "Shadow": ("#385344", "#537079"),
        "Highlight": ("#345a46", "#d2eae5"),
        "HighlightedText": ("#effaf1", "#172838"),
        "PlaceholderText": ("#b2c1b5", "#4e6577"),
        "ToolTipBase": ("#25342a", "#ffffff"),
        "ToolTipText": ("#effaf1", "#172838"),
        "Link": ("#a9dfbd", "#145e53"),
    }
    for role, (dark_color, light_color) in colors.items():
        palette.setColor(getattr(QPalette.ColorRole, role), QColor(dark_color if dark else light_color))
    for role in (QPalette.ColorRole.Text, QPalette.ColorRole.WindowText, QPalette.ColorRole.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor("#adbbaf" if dark else "#627583"))
    app.setPalette(palette)
    name = "theme_dark.qss" if dark else "theme.qss"
    app.setStyleSheet(bundled(f"desktop/app/ui/{name}").read_text(encoding="utf-8"))


def watch_system_theme(app):
    timer = QTimer(app, interval=1500)
    timer.timeout.connect(lambda: update_theme(app) if app.property("themeMode") == "system" else None)
    timer.start()
