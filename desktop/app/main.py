import logging
import subprocess
import sys

from PySide6.QtCore import QLibraryInfo, QTranslator, Qt
from PySide6.QtWidgets import QApplication

from .config import DATA, DESKTOP, Settings, prepare_data
from .ui.appearance import apply_theme, watch_system_theme
from .ui.common import message


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("拾影工坊")
    app.setStyle("Fusion")
    app.setAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs)
    translator = QTranslator(app)
    if translator.load("qtbase_zh_CN", QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)):
        app.installTranslator(translator)
    controller = instance = window = None
    result = 1
    try:
        settings = Settings()
        apply_theme(app, settings.get("themeMode"))
        watch_system_theme(app)
        prepare_data()
        logging.basicConfig(filename=DATA / "logs" / "desktop.log", encoding="utf-8",
                            level=logging.INFO, format="%(asctime)s %(message)s")
        from shared.engine.contracts import load
        from .controller import Controller
        from .platform_win.single_instance import SingleInstance
        from .ui.window import Window

        load()
        instance = SingleInstance()
        if not instance.start():
            return 0
        controller = Controller(settings)
        window = Window(controller)
        instance.activate = window.activate
        window.show()
        if instance.pending:
            window.activate()
        result = app.exec()
    except Exception as exc:
        logging.error("桌面启动未完成：%s", type(exc).__name__)
        message(None, "无法打开拾影工坊", "请检查项目文件是否完整，或重新准备本机工具后再试。")
    finally:
        try:
            if controller:
                controller.close()
        finally:
            if instance:
                instance.close()
    if window and window.repair:
        subprocess.Popen(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
                          "-File", str(DESKTOP / "scripts" / "bootstrap.ps1"), "-ForceRepair"],
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return result


if __name__ == "__main__":
    raise SystemExit(main())
