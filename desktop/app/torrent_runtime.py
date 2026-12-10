"""Pinned libtorrent runtime and offline P0 worker self-test."""

import ctypes
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import stat
import sys
import sysconfig
import tempfile
import time
from ctypes import wintypes as w
from pathlib import Path, PureWindowsPath
from zipfile import ZipFile

from desktop.app.platform_win.job_object import api, kernel
from shared.engine.runtime_paths import BUNDLE_DIR, bundled

VERSION = "2.1.3"
WHEEL_FILENAME = "libtorrent-2.1.3-cp312-cp312-win_amd64.whl"
WHEEL_SIZE = 5002426
WHEEL_SHA256 = "9cb8cbf4dc96b9570908d3db606bd2d50cd951b9568e7b7c0fb95e13734929e9"
PYD_MEMBER = "libtorrent/__init__.cp312-win_amd64.pyd"
MAX_MEMBER_SIZE = 32 * 1024 * 1024
MSVCP_NAME = "MSVCP140.dll"

_dll_directories = []
_msvcp_dll = None


def _checked_path(path, *, file=False, create=False):
    path = Path(path).absolute()
    if ".." in path.parts:
        raise ValueError(f"Unsafe torrent runtime path: {path}")
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            if not create or (part == path and file):
                raise
            part.mkdir(exist_ok=True)
            info = part.lstat()
        expected = stat.S_ISREG if part == path and file else stat.S_ISDIR
        if (not expected(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError(f"Unsafe torrent runtime path: {part}")
    return path


def _wheel_members(archive):
    members = []
    seen = set()
    for member in archive.infolist():
        name = member.orig_filename
        parts = name.split("/")
        windows_path = PureWindowsPath(name)
        if (windows_path.drive or windows_path.root or "\\" in name
                or any(part in ("", ".", "..") or part.endswith((".", " "))
                       or PureWindowsPath(part).is_reserved()
                       or any(char in '<>:"|?*' or ord(char) < 32 for char in part)
                       for part in parts)):
            raise ValueError(f"Unsafe wheel member path: {name!r}")
        unix_mode = member.external_attr >> 16
        if (stat.S_IFMT(unix_mode) not in (0, stat.S_IFREG)
                or unix_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
                or member.external_attr & (stat.FILE_ATTRIBUTE_DIRECTORY
                                           | stat.FILE_ATTRIBUTE_REPARSE_POINT
                                           | stat.FILE_ATTRIBUTE_DEVICE)):
            raise ValueError(f"Wheel member is not a regular file: {name!r}")
        if member.file_size > MAX_MEMBER_SIZE:
            raise ValueError(f"Wheel member exceeds 32 MiB: {name!r}")
        if name.casefold() in seen:
            raise ValueError(f"Duplicate wheel member: {name!r}")
        seen.add(name.casefold())
        if parts[0] == "libtorrent" and len(parts) > 1:
            members.append(member)
        elif parts[0] != f"libtorrent-{VERSION}.dist-info" or len(parts) < 2:
            raise ValueError(f"Unexpected wheel member path: {name!r}")
    if not any(member.filename == PYD_MEMBER for member in members):
        raise ValueError(f"Wheel is missing {PYD_MEMBER}")
    return members


def extract_wheel(wheel_path, target_dir):
    """Verify and extract the pinned wheel into a fresh libtorrent subdirectory."""
    with Path(wheel_path).open("rb") as source:
        data = source.read(WHEEL_SIZE + 1)
    if len(data) != WHEEL_SIZE:
        raise ValueError(f"Wheel size does not match the expected {WHEEL_SIZE} bytes")
    if hashlib.sha256(data).hexdigest() != WHEEL_SHA256:
        raise ValueError("Wheel SHA-256 does not match the pinned digest")

    with ZipFile(io.BytesIO(data)) as archive:
        members = _wheel_members(archive)
        target = _checked_path(target_dir, create=True)
        destination = target / "libtorrent"
        if os.path.lexists(destination):
            raise FileExistsError(f"Torrent extension destination already exists: {destination}")
        with tempfile.TemporaryDirectory(prefix=".libtorrent-", dir=target) as staging:
            staging = Path(staging)
            for member in members:
                output = staging / member.filename
                output.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source, output.open("xb") as destination_file:
                    shutil.copyfileobj(source, destination_file)
            (staging / "libtorrent").rename(destination)


def _msvcp_path(win):
    relatives = (f"shiboken6/{MSVCP_NAME}", f"PySide6/{MSVCP_NAME}")
    if getattr(sys, "frozen", False):
        for relative in (*relatives, MSVCP_NAME):
            candidate = bundled(relative)
            # bundled() may fall back to the executable's directory.
            if candidate == BUNDLE_DIR / relative and os.path.lexists(candidate):
                return _checked_path(candidate, file=True)
        raise FileNotFoundError(f"{MSVCP_NAME} is missing from the application bundle")

    site_packages = Path(sysconfig.get_path("platlib"))
    for relative in relatives:
        candidate = site_packages / relative
        if os.path.lexists(candidate):
            return _checked_path(candidate, file=True)
    get_system_directory = api(win, "GetSystemDirectoryW", w.UINT, w.LPWSTR, w.UINT)
    buffer = ctypes.create_unicode_buffer(32768)
    length = get_system_directory(buffer, len(buffer))
    if not length:
        raise ctypes.WinError(ctypes.get_last_error())
    if length >= len(buffer):
        raise OSError("Windows system directory path is too long")
    return _checked_path(Path(buffer.value) / MSVCP_NAME, file=True)


def _module_path(win, handle):
    get_filename = api(win, "GetModuleFileNameW", w.DWORD, w.HMODULE, w.LPWSTR, w.DWORD)
    buffer = ctypes.create_unicode_buffer(32768)
    length = get_filename(handle, buffer, len(buffer))
    if not length:
        raise ctypes.WinError(ctypes.get_last_error())
    if length >= len(buffer):
        raise OSError("Windows module path is too long")
    return Path(buffer.value)


def load_libtorrent(extension_dir):
    """Load the native module from the checked extension path and report its CRT."""
    global _msvcp_dll

    if os.name != "nt":
        raise RuntimeError("The pinned torrent runtime requires Windows")
    pyd_path = _checked_path(Path(extension_dir) / PYD_MEMBER, file=True)
    if "libtorrent" in sys.modules:
        raise RuntimeError("libtorrent is already registered in this process")
    win = kernel()
    dll_path = _msvcp_path(win)
    for directory in (dll_path.parent, pyd_path.parent):
        _dll_directories.append(os.add_dll_directory(str(directory)))
    _msvcp_dll = ctypes.WinDLL(str(dll_path))

    loader = importlib.machinery.ExtensionFileLoader("libtorrent", str(pyd_path))
    spec = importlib.util.spec_from_loader("libtorrent", loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules["libtorrent"] = module
    try:
        loader.exec_module(module)
        if getattr(module, "__version__", None) not in (VERSION, VERSION + ".0"):
            raise RuntimeError(f"Unexpected libtorrent version: {getattr(module, '__version__', None)!r}")
        get_handle = api(win, "GetModuleHandleW", w.HMODULE, w.LPCWSTR)
        handle = get_handle(MSVCP_NAME)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        msvcp_path = _module_path(win, handle)
    except Exception:
        del sys.modules["libtorrent"]
        raise
    return module, pyd_path, msvcp_path


def _qt_loaded():
    bindings = {"pyside6", "shiboken6"}
    if any(name.split(".", 1)[0].lower() in bindings for name in sys.modules):
        return True
    win = kernel()
    current_process = api(win, "GetCurrentProcess", w.HANDLE)()
    enum_modules = api(win, "K32EnumProcessModules", w.BOOL, w.HANDLE,
                       ctypes.POINTER(w.HMODULE), w.DWORD, ctypes.POINTER(w.DWORD))
    handles = (w.HMODULE * 128)()
    needed = w.DWORD()
    while True:
        if not enum_modules(current_process, handles, ctypes.sizeof(handles), ctypes.byref(needed)):
            raise ctypes.WinError(ctypes.get_last_error())
        if needed.value <= ctypes.sizeof(handles):
            break
        handles = (w.HMODULE * (needed.value // ctypes.sizeof(w.HMODULE)))()
    for handle in handles[:needed.value // ctypes.sizeof(w.HMODULE)]:
        parts = [part.lower() for part in _module_path(win, handle).parts]
        name = parts[-1]
        if ((name.startswith("qt6") and name.endswith(".dll"))
                or any(binding in name for binding in bindings)
                or (name.endswith(".pyd") and bindings.intersection(parts[:-1]))):
            return True
    return False


def _self_test_torrent():
    # The two files occupy one v1 piece each, with no tracker or web seed.
    pieces = b"".join(hashlib.sha1(value * 16384, usedforsecurity=False).digest()
                      for value in (b"a", b"b"))
    return (b"d4:infod5:filesl"
            b"d6:lengthi16384e4:pathl9:alpha.binee"
            b"d6:lengthi16384e4:pathl8:beta.bineee"
            b"4:name3:dir12:piece lengthi16384e6:pieces40:" + pieces + b"7:privatei1eee")


def _probe_priorities(lt, save_path):
    alerts = lt.alert.category_t
    session = lt.session({
        "listen_interfaces": "",
        "enable_dht": False,
        "enable_lsd": False,
        "enable_upnp": False,
        "enable_natpmp": False,
        "enable_ip_notifier": False,
        "enable_outgoing_tcp": False,
        "enable_incoming_tcp": False,
        "enable_outgoing_utp": False,
        "enable_incoming_utp": False,
        "alert_mask": alerts.storage_notification | alerts.error_notification,
    }, 0)
    handle = None
    try:
        if session.is_listening():
            raise RuntimeError("Offline torrent self-test opened a listener")
        params = lt.add_torrent_params()
        params.ti = lt.torrent_info(_self_test_torrent())
        params.save_path = str(save_path)
        params.flags |= lt.torrent_flags.default_dont_download | lt.torrent_flags.disable_pex
        params.flags &= ~lt.torrent_flags.auto_managed
        handle = session.add_torrent(params)
        storage = handle.torrent_file().files()
        files = [{"index": index, "path": storage.file_path(index).replace(os.sep, "/"),
                  "size": storage.file_size(index)} for index in range(storage.num_files())]
        handle.prioritize_files([0, 4])
        deadline = time.monotonic() + 5
        priority_alert = False
        while (remaining := deadline - time.monotonic()) > 0:
            session.wait_for_alert(min(100, max(1, int(remaining * 1000))))
            for alert in session.pop_alerts():
                if isinstance(alert, lt.file_prio_alert) and alert.handle == handle:
                    priority_alert = True
            if priority_alert:
                priorities = list(handle.get_file_priorities())
                if priorities == [0, 4]:
                    return files, priorities
        raise TimeoutError("No file_prio_alert with priorities [0, 4] within 5 seconds")
    finally:
        try:
            if handle is not None:
                session.remove_torrent(handle)
        finally:
            del session


def run_self_test(root):
    lt, pyd_path, msvcp_path = load_libtorrent(root / "extensions" / "torrent" / VERSION)
    test_root = _checked_path(root / "torrents_selftest", create=True)
    with tempfile.TemporaryDirectory(prefix="p0-", dir=test_root) as temporary:
        files, priorities = _probe_priorities(lt, temporary)
    qt_loaded = _qt_loaded()
    if qt_loaded:
        raise RuntimeError("Qt or its Python bindings were loaded into the torrent worker")
    print(json.dumps({"ok": True, "version": lt.__version__, "pydPath": str(pyd_path),
                      "msvcpPath": str(msvcp_path), "files": files,
                      "filePriorities": priorities, "qtLoaded": qt_loaded}))
    return 0


def run_torrent_worker(root, *, self_test=False):
    if not self_test:
        from .torrent_worker import run_worker_loop
        return run_worker_loop(root)
    try:
        return run_self_test(root)
    except Exception as exc:
        print(f"TORRENT_SELF_TEST_FAILED: {exc}", file=sys.stderr)
        return 1


def finish_worker_process(exit_code):
    if _msvcp_dll is None:
        return
    # The pinned wheel can hang during interpreter finalization on Windows.
    # The worker has already released the session and cleaned the temporary data.
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except (OSError, ValueError):
        exit_code = 1
    os._exit(exit_code)
