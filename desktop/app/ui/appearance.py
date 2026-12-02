from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QColor, QPalette

from shared.engine.runtime_paths import bundled

from ..config import windows_dark_theme
from .icons import WorkshopStyle, refresh_all


def apply_theme(app, mode):
    if not app.property("workshopStyle"):
        app.setStyle(WorkshopStyle())
        app.setProperty("workshopStyle", True)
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
        "Window": ("#18191d", "#f5f6f8"),
        "WindowText": ("#f0f2f6", "#181c24"),
        "Base": ("#1a1c22", "#f9fafc"),
        "AlternateBase": ("#21232a", "#f1f4f9"),
        "Text": ("#f0f2f6", "#181c24"),
        "Button": ("#272a33", "#ffffff"),
        "ButtonText": ("#f0f2f6", "#181c24"),
        "Mid": ("#596477", "#8a94a6"),
        "Dark": ("#343846", "#d5dce6"),
        "Shadow": ("#131418", "#dfe4ec"),
        "Highlight": ("#23314a", "#eaf1ff"),
        "HighlightedText": ("#cfe0ff", "#1d4ed8"),
        "PlaceholderText": ("#9ea6b5", "#5c6678"),
        "ToolTipBase": ("#21232a", "#ffffff"),
        "ToolTipText": ("#f0f2f6", "#181c24"),
        "Link": ("#9cc2ff", "#1d4ed8"),
    }
    for role, (dark_color, light_color) in colors.items():
        palette.setColor(getattr(QPalette.ColorRole, role), QColor(dark_color if dark else light_color))
    for role in (QPalette.ColorRole.Text, QPalette.ColorRole.WindowText, QPalette.ColorRole.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor("#9ea6b5" if dark else "#5c6678"))
    app.setPalette(palette)
    name = "theme_dark.qss" if dark else "theme.qss"
    app.setStyleSheet(bundled(f"desktop/app/ui/{name}").read_text(encoding="utf-8"))
    refresh_all(app)


def watch_system_theme(app):
    timer = QTimer(app, interval=1500)
    timer.timeout.connect(lambda: update_theme(app) if app.property("themeMode") == "system" else None)
    timer.start()
