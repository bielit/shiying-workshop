import sys


def attach_worker_streams():
    """Recover redirected handles when the windowed bootloader has no Python streams."""
    import ctypes as c
    import msvcrt
    import os
    from ctypes import wintypes as w

    from desktop.app.platform_win.job_object import api, kernel

    native_handle = api(kernel(), "GetStdHandle", w.HANDLE, w.DWORD)
    for name, index, mode in (("stdin", -10, "r"), ("stdout", -11, "w"), ("stderr", -12, "w")):
        if getattr(sys, name) is not None:
            continue
        handle = native_handle(index)
        if handle is None or handle == c.c_void_p(-1).value:
            if name != "stderr":
                return False
            stream = open(os.devnull, mode, encoding="utf-8")
        else:
            flags = os.O_BINARY | (os.O_RDONLY if mode == "r" else os.O_WRONLY)
            stream = os.fdopen(msvcrt.open_osfhandle(handle, flags), mode, encoding="utf-8")
        setattr(sys, name, stream)
        setattr(sys, "__" + name + "__", stream)
    return True


def run_headless():
    mode = "--worker" if "--worker" in sys.argv else "--resolve-proxy"
    sys.argv.remove(mode)
    if getattr(sys, "frozen", False) and not attach_worker_streams():
        return 2
    if mode == "--resolve-proxy":
        from desktop.app.platform_win.proxy import main as resolve_proxy
        return resolve_proxy()
    if "--local-probe" in sys.argv:
        sys.argv.remove("--local-probe")
        from desktop.app.worker_host import local_probe
        return local_probe()
    if getattr(sys, "frozen", False):
        from desktop.app.worker_hooks import sitecustomize
    from shared.engine.worker import main as worker_main
    return worker_main()


def main():
    if "--worker" in sys.argv[1:] or "--resolve-proxy" in sys.argv[1:]:
        return run_headless()

    import logging
    import subprocess

    from shared.engine.runtime_paths import FROZEN, bundled

    if FROZEN:
        import os
        os.environ["QT_PLUGIN_PATH"] = str(bundled("PySide6/plugins"))

    from PySide6.QtCore import QLibraryInfo, QTimer, QTranslator, Qt
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication

    from desktop.app.config import DATA, DESKTOP, Settings, prepare_data
    from desktop.app.ui.appearance import apply_theme, watch_system_theme
    from desktop.app.ui.common import message

    smoke = "--smoke-test" in sys.argv[1:]
    if smoke:
        sys.argv.remove("--smoke-test")
    app = QApplication(sys.argv)
    app.setApplicationName("拾影工坊")
    app.setWindowIcon(QIcon(str(bundled("desktop/app/ui/app_icon.ico"))))
    app.setStyle("Fusion")
    app.setAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs)
    translator = QTranslator(app)
    translations = (str(bundled("PySide6/translations")) if FROZEN
                    else QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath))
    if translator.load("qtbase_zh_CN", translations):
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
        from desktop.app.controller import Controller
        from desktop.app.platform_win.single_instance import SingleInstance
        from desktop.app.ui.window import Window

        load()
        instance = SingleInstance()
        if not instance.start():
            return int(smoke)
        controller = Controller(settings)
        window = Window(controller)
        instance.activate = window.activate
        window.show()
        if instance.pending:
            window.activate()
        if smoke:
            smoke_check(app, window, controller, apply_theme)
            QTimer.singleShot(0, window.close)
        result = app.exec()
    except Exception as exc:
        if smoke:
            logging.exception("便携启动自检失败")
        else:
            logging.error("桌面启动未完成：%s", type(exc).__name__)
            hint = "请确认便携包已完整解压，且所在目录可以写入。" if FROZEN else "请检查项目文件是否完整，或重新准备本机工具后再试。"
            message(None, "无法打开拾影工坊", hint)
    finally:
        try:
            if controller:
                controller.close()
        finally:
            if instance:
                instance.close()
    if window and window.repair and not FROZEN:
        subprocess.Popen(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
                          "-File", str(DESKTOP / "scripts" / "bootstrap.ps1"), "-ForceRepair"],
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return result


def smoke_check(app, window, controller, apply_theme):
    import logging
    import ssl

    import certifi
    import httpx
    import qrcode
    import uvicorn
    from PIL import Image
    from yt_dlp.extractor import get_info_extractor

    from desktop.app.lan.server import Network, make_app
    from shared.engine.transport import tls_context

    if window.stack.count() != 5 or app.windowIcon().pixmap(32, 32).isNull():
        raise RuntimeError("页面或图标没有加载")
    apply_theme(app, "light")
    light = app.styleSheet()
    apply_theme(app, "dark")
    if not light or not app.styleSheet() or light == app.styleSheet():
        raise RuntimeError("两套主题没有加载")
    lan = make_app(controller.repo, controller.pairing, Network("192.168.0.1", 24))
    uvicorn.Config(lan, proxy_headers=False, log_config=None, ws="none").load()
    certs = ssl.create_default_context(cafile=certifi.where())
    with httpx.Client(proxy="socks5://127.0.0.1:1", verify=certs, trust_env=False):
        pass
    if (not tls_context().get_ca_certs() or not isinstance(qrcode.make("Shiying").get_image(), Image.Image)
            or get_info_extractor("Twitter").ie_key() != "Twitter"):
        raise RuntimeError("证书、二维码或媒体提取器没有加载")
    logging.info("便携启动自检通过：%s，5 个页面、双主题、图标、LAN、SOCKS、TLS、二维码、媒体提取器",
                 app.platformName())


if __name__ == "__main__":
    raise SystemExit(main())
