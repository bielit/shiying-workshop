import argparse
import os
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


def run_tool(args):
    if getattr(sys, "frozen", False) and os.name == "nt" and not attach_worker_streams():
        return 2
    if args.resolve_proxy:
        if os.name == "nt":
            from desktop.app.platform_win.proxy import main as resolve_proxy
            return resolve_proxy()
        import json
        from desktop.app.platform_runtime import system_route
        url, *_ = json.load(sys.stdin)
        print(json.dumps(system_route(url)))
        return 0
    if args.life_fd is not None:
        from desktop.app.platform_runtime import supervise_worker
        return supervise_worker(args.life_fd, ["--local-probe"] if args.local_probe else [])
    if args.local_probe:
        from desktop.app.worker_host import local_probe
        return local_probe()
    from desktop.app.worker_hooks import sitecustomize
    from shared.engine.worker import main as worker_main
    return worker_main()


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    for flag in ("worker", "torrent-worker", "resolve-proxy", "headless", "smoke-test", "init-admin"):
        mode.add_argument("--" + flag, action="store_true")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--web-admin", action="store_true")
    parser.add_argument("--local-probe", action="store_true")
    parser.add_argument("--life-fd", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--data-dir")
    args = parser.parse_args()
    if args.self_test and not args.torrent_worker:
        parser.error("--self-test requires --torrent-worker")
    if args.torrent_worker and (args.web_admin or args.local_probe or args.life_fd is not None):
        parser.error("--torrent-worker cannot be combined with --web-admin, --local-probe or --life-fd")
    if args.web_admin and (args.worker or args.resolve_proxy or args.smoke_test or args.init_admin):
        parser.error("--web-admin is reserved for headless mode")
    if ((args.local_probe or args.life_fd is not None) and not args.worker
            or args.life_fd is not None and os.name == "nt"):
        parser.error("--local-probe requires --worker")

    from desktop.app.config import data_dir

    if args.smoke_test and args.data_dir is None and not os.environ.get("SHIYING_DATA_DIR"):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory(prefix="shiying-smoke-", ignore_cleanup_errors=True) as temporary:
            return run_gui(data_dir(temporary), smoke=True)
    root = data_dir(args.data_dir)
    os.environ["SHIYING_DATA_DIR"] = str(root)
    if args.torrent_worker:
        from shared.engine.runtime_paths import FROZEN

        if FROZEN and os.name == "nt" and not attach_worker_streams():
            return 2
        if args.self_test:
            from desktop.app.torrent_runtime import run_torrent_worker
            return run_torrent_worker(root, self_test=True)

        from desktop.app.torrent_worker import run_worker_loop
        return run_worker_loop(root)
    if args.worker or args.resolve_proxy:
        return run_tool(args)
    if args.init_admin:
        import getpass
        import warnings

        from desktop.app.daemon import initialize_admin

        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                password = getpass.getpass("管理员新口令（至少 16 字符）：")
                if password != getpass.getpass("再次输入新口令："):
                    raise ValueError("两次输入的口令不同。")
            initialize_admin(root, password)
        except (getpass.GetPassWarning, EOFError, KeyboardInterrupt):
            print("设置已取消。请在支持隐藏输入的交互终端运行。", file=sys.stderr)
            return 1
        except (ValueError, OSError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print("管理员口令已设置。")
        return 0
    if args.headless or args.web_admin:
        from desktop.app.daemon import run_daemon
        try:
            return run_daemon(root, args.web_admin)
        except Exception as exc:
            import logging
            logging.exception("后台引擎启动或运行失败")
            if sys.stderr:
                print(str(exc), file=sys.stderr)
            return 1
    return run_gui(root, args.smoke_test)


def run_gui(root, smoke=False):
    import logging
    import subprocess

    from shared.engine.runtime_paths import APP_DIR, FROZEN, bundled, read_product_version

    if FROZEN:
        os.environ["QT_PLUGIN_PATH"] = str(bundled("PySide6/plugins"))

    from PySide6.QtCore import QLibraryInfo, QTimer, QTranslator, Qt
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication

    from desktop.app.controller import Controller
    from desktop.app.engine_client import EngineClient
    from desktop.app.platform_win.single_instance import SingleInstance
    from desktop.app.ui.appearance import apply_theme, watch_system_theme
    from desktop.app.ui.common import message
    from desktop.app.ui.window import Window

    app = QApplication([sys.argv[0]])
    app.setApplicationName("拾影工坊")
    app.setApplicationVersion(read_product_version()["version"])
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
        instance = SingleInstance(root)
        if not instance.start():
            return int(smoke)
        controller = Controller(EngineClient(root), auto_start=True)
        logging.basicConfig(filename=root / "logs" / "desktop.log", encoding="utf-8",
                            level=logging.INFO, format="%(asctime)s %(message)s")
        apply_theme(app, controller.preferences.get("themeMode"))
        watch_system_theme(app)
        window = Window(controller)
        instance.activate = window.activate
        window.show()
        if instance.pending:
            window.activate()
        if smoke:
            smoke_check(app, window, controller, apply_theme)
            window.exiting = True
            QTimer.singleShot(0, app.quit)
        else:
            controller.start_polling()
        result = app.exec()
    except Exception as exc:
        logging.exception("拾影工坊启动失败")
        if not smoke:
            message(None, "无法打开拾影工坊", str(exc))
    finally:
        try:
            if controller:
                try:
                    if smoke and controller.spawned and controller.spawned.pid == controller.client.identity["pid"]:
                        controller.stop_engine()
                        if controller.spawned.wait(timeout=3) != 0:
                            result = 1
                except Exception:
                    logging.exception("便携启动自检未能停止后台引擎")
                    result = 1
                finally:
                    controller.close()
        finally:
            if instance:
                instance.close()
            if smoke:
                root_logger = logging.getLogger()
                for handler in list(root_logger.handlers):
                    root_logger.removeHandler(handler)
                    try:
                        handler.close()
                    except Exception:
                        pass
    if window and window.repair and not FROZEN:
        subprocess.Popen(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
                          "-File", str(APP_DIR / "scripts" / "bootstrap.ps1"), "-ForceRepair"],
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return result


def smoke_check(app, window, controller, apply_theme):
    import logging
    import ssl

    import certifi
    import qrcode
    import socks
    import uvicorn
    from PySide6.QtWidgets import QLabel, QLineEdit, QWidget
    from yt_dlp.extractor import get_info_extractor

    from desktop.app.lan.server import Network, make_app
    from shared.engine.transport import tls_context

    pages = (window.preview, window.convert, window.queue, window.library, window.lan, window.settings)
    if not controller.instance_id or window.stack.count() != 6 or app.windowIcon().pixmap(32, 32).isNull():
        raise RuntimeError("页面或图标没有加载")
    themes, nav_artwork = [], []
    for mode in ("light", "dark"):
        apply_theme(app, mode)
        themes.append(app.styleSheet())
        images = []
        for index, page in enumerate(pages):
            window.buttons[index].click()
            if window.stack.currentWidget() is not page or page.layout() is None:
                raise RuntimeError(f"第 {index + 1} 个页面没有加载")
            nav = window.buttons[index].icon().pixmap(18, 18).toImage()
            if nav.isNull():
                raise RuntimeError(f"{mode} 主题第 {index + 1} 个导航图标没有加载")
            images.append(nav)
            artwork = [widget for widget in page.findChildren(QWidget)
                       if widget.property("svgIcon")]
            search_icons = [action.icon().pixmap(16, 16) for field in page.findChildren(QLineEdit)
                            for action in field.actions() if action.property("svgIcon")]
            if not artwork or any((widget.pixmap() if isinstance(widget, QLabel)
                                   else widget.icon().pixmap(widget.iconSize())).isNull() for widget in artwork):
                raise RuntimeError(f"{mode} 主题第 {index + 1} 个页面图标没有加载")
            if any(image.isNull() for image in search_icons) or page.grab().isNull():
                raise RuntimeError(f"{mode} 主题第 {index + 1} 个页面未能渲染")
        nav_artwork.append(images)
    window.navigate(0)
    if not all(themes) or themes[0] == themes[1]:
        raise RuntimeError("两套主题没有加载")
    if any(before == after for before, after in zip(*nav_artwork)):
        raise RuntimeError("切换主题后导航图标没有重绘")
    lan = make_app(None, None, Network("192.168.0.1", 24))
    uvicorn.Config(lan, proxy_headers=False, log_config=None, ws="none").load()
    certs = ssl.create_default_context(cafile=certifi.where())
    with socks.socksocket() as proxy:
        proxy.set_proxy(socks.SOCKS5, "127.0.0.1", 1)
    qr = qrcode.QRCode()
    qr.add_data("Shiying")
    matrix = qr.get_matrix()
    if (not certs.get_ca_certs() or not tls_context().get_ca_certs() or not matrix or not any(map(any, matrix))
            or get_info_extractor("Twitter").ie_key() != "Twitter"):
        raise RuntimeError("证书、二维码或媒体提取器没有加载")
    logging.info("便携启动自检通过：%s，%d 个页面、双主题、图标、LAN、SOCKS、TLS、二维码、媒体提取器",
                 app.platformName(), len(pages))


if __name__ == "__main__":
    exit_code = main()
    torrent_runtime = sys.modules.get("desktop.app.torrent_runtime")
    if torrent_runtime is not None:
        torrent_runtime.finish_worker_process(exit_code)
    raise SystemExit(exit_code)
