"""Platform facilities shared by the engine and its local clients."""
import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from uuid import uuid4

from shared.engine.runtime_paths import FROZEN, SOURCE_ROOT


def checked_media_path(root, *names, file=False):
    """Check each component without following symlinks or Windows reparse points."""
    path = root
    for index, name in enumerate((None, *names)):
        if name is not None:
            if Path(name).name != name or name in (".", ".."):
                raise PermissionError("扩展包路径无效")
            path /= name
        info = path.lstat()
        expected = stat.S_ISREG if file and index == len(names) else stat.S_ISDIR
        if (not expected(info.st_mode) or getattr(info, "st_file_attributes", 0)
                & stat.FILE_ATTRIBUTE_REPARSE_POINT or not path.resolve().is_relative_to(root)):
            raise PermissionError("扩展包路径不安全")
    return path


def check_media_tree(root, *names):
    path = checked_media_path(root, *names)
    with os.scandir(path) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                check_media_tree(root, *names, entry.name)
            else:
                checked_media_path(root, *names, entry.name, file=True)
    return path


def root_key(root):
    return hashlib.sha256(os.fsencode(os.path.normcase(str(root.resolve())))).hexdigest()


def entry_args(*args):
    prefix = [sys.executable] if FROZEN else [sys.executable, "-B", "-m", "desktop.app.main"]
    return [*prefix, *args]


def process_command(args, env):
    if os.name == "nt" and not FROZEN and sys.prefix != sys.base_prefix:
        # CPython's Windows venv redirector otherwise adds a second process before the
        # daemon or worker starts. Preserve its venv lookup while supervising Python itself.
        env["__PYVENV_LAUNCHER__"] = args[0]
        base = Path(sys._base_executable).with_name(Path(args[0]).name)
        return [str(base), *args[1:]]
    return args


def start_engine(root):
    flags = subprocess.DETACHED_PROCESS if os.name == "nt" else 0
    env = os.environ.copy()
    args = process_command(entry_args("--headless", "--data-dir", str(root)), env)
    return subprocess.Popen(args, env=env,
                            cwd=None if FROZEN else SOURCE_ROOT, start_new_session=os.name != "nt",
                            creationflags=flags, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


class EngineLock:
    def __init__(self, root, filename="engine.lock"):
        self.path = root / filename
        self.handle = None

    def acquire(self):
        if os.name == "nt":
            import ctypes as c
            from ctypes import wintypes as w
            from .platform_win.job_object import api, kernel

            dll = kernel()
            open_file = api(dll, "CreateFileW", w.HANDLE, w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p,
                            w.DWORD, w.DWORD, w.HANDLE)
            handle = open_file(str(self.path), 0xC0000000, 0, None, 4, 0x00200080, None)
            if handle == c.c_void_p(-1).value:
                error = c.get_last_error()
                if error in (32, 33):
                    return False
                raise c.WinError(error)
            self.handle = handle
            self.release = api(dll, "CloseHandle", w.BOOL, w.HANDLE)
        else:
            import fcntl

            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                return False
            except BaseException:
                os.close(fd)
                raise
            self.handle = fd
            self.release = os.close
        return True

    def close(self):
        if self.handle is not None:
            self.release(self.handle)
            self.handle = None


class WindowsPrivacy:
    """Create and verify an owner-only DACL before handling discovery credentials."""
    def __init__(self):
        import ctypes as c
        from ctypes import wintypes as w
        from .platform_win.job_object import api, kernel

        dll = kernel()
        adv = c.WinDLL("advapi32", use_last_error=True)
        self.free = api(dll, "LocalFree", c.c_void_p, c.c_void_p)
        current_process = api(dll, "GetCurrentProcess", w.HANDLE)
        open_token = api(adv, "OpenProcessToken", w.BOOL, w.HANDLE, w.DWORD, c.POINTER(w.HANDLE))
        self.close_handle = api(dll, "CloseHandle", w.BOOL, w.HANDLE)
        token_info = api(adv, "GetTokenInformation", w.BOOL, w.HANDLE, c.c_int, c.c_void_p,
                         w.DWORD, c.POINTER(w.DWORD))
        sid_string = api(adv, "ConvertSidToStringSidW", w.BOOL, c.c_void_p, c.POINTER(w.LPWSTR))
        size = w.DWORD()
        token = w.HANDLE()
        self.check(open_token(current_process(), 8, c.byref(token)))
        try:
            token_info(token, 1, None, 0, c.byref(size))
            buf = c.create_string_buffer(size.value)
            self.check(token_info(token, 1, buf, size, c.byref(size)))
        finally:
            self.close_handle(token)
        sid = w.LPWSTR()
        self.check(sid_string(c.cast(buf, c.POINTER(c.c_void_p))[0], c.byref(sid)))
        try:
            self.sddl = f"O:{sid.value}D:P(A;;FA;;;{sid.value})"
        finally:
            self.free(c.cast(sid, c.c_void_p))
        self.to_sd = api(adv, "ConvertStringSecurityDescriptorToSecurityDescriptorW", w.BOOL,
                         w.LPCWSTR, w.DWORD, c.POINTER(c.c_void_p), c.c_void_p)
        self.to_string = api(adv, "ConvertSecurityDescriptorToStringSecurityDescriptorW", w.BOOL,
                             c.c_void_p, w.DWORD, w.DWORD, c.POINTER(w.LPWSTR), c.c_void_p)
        self.get_security = api(adv, "GetFileSecurityW", w.BOOL, w.LPCWSTR, w.DWORD,
                                c.c_void_p, w.DWORD, c.POINTER(w.DWORD))
        self.create_dir = api(dll, "CreateDirectoryW", w.BOOL, w.LPCWSTR, c.c_void_p)
        self.create_file = api(dll, "CreateFileW", w.HANDLE, w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p,
                               w.DWORD, w.DWORD, w.HANDLE)

    @staticmethod
    def check(result):
        if not result:
            import ctypes as c
            raise c.WinError(c.get_last_error())

    def verify(self, path, directory):
        import ctypes as c
        from ctypes import wintypes as w

        info = path.lstat()
        expected = stat.S_ISDIR if directory else stat.S_ISREG
        if not expected(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise PermissionError(f"引擎发现路径不安全：{path}")
        size = w.DWORD()
        self.get_security(str(path), 5, None, 0, c.byref(size))
        buf = c.create_string_buffer(size.value)
        self.check(self.get_security(str(path), 5, buf, size, c.byref(size)))
        result = w.LPWSTR()
        self.check(self.to_string(buf, 1, 5, c.byref(result), None))
        try:
            if result.value != self.sddl:
                raise PermissionError(f"引擎发现路径权限不安全：{path}")
        finally:
            self.free(c.cast(result, c.c_void_p))

    def create(self, path, directory=False):
        import ctypes as c
        import msvcrt
        from ctypes import wintypes as w

        class Attributes(c.Structure):
            _fields_ = [("size", w.DWORD), ("descriptor", c.c_void_p), ("inherit", w.BOOL)]

        sd = c.c_void_p()
        self.check(self.to_sd(self.sddl, 1, c.byref(sd), None))
        try:
            attrs = Attributes(c.sizeof(Attributes), sd, False)
            if directory:
                if not self.create_dir(str(path), c.byref(attrs)) and c.get_last_error() != 183:
                    self.check(False)
                return None
            handle = self.create_file(str(path), 0x40000000, 0, c.byref(attrs), 1, 0x80, None)
            self.check(handle != c.c_void_p(-1).value)
            try:
                return msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
            except BaseException:
                self.close_handle(handle)
                raise
        finally:
            self.free(sd)


def verify_private(path, directory=False):
    info = path.lstat()
    expected = stat.S_IFDIR | 0o700 if directory else stat.S_IFREG | 0o600
    if info.st_uid != os.getuid() or info.st_mode != expected or (not directory and info.st_nlink != 1):
        raise PermissionError(f"引擎私有路径权限不安全：{path}")


class Discovery:
    def __init__(self, root):
        if os.name == "nt":
            self.windows = WindowsPrivacy()
            parent = Path(os.environ["LOCALAPPDATA"]) / "Temp"
            if not parent.is_dir():
                parent = Path(tempfile.gettempdir())
            owner = hashlib.sha256(self.windows.sddl.encode("ascii")).hexdigest()[:16]
            directory = parent / ("ShiyingEngine-" + owner)
            self.windows.create(directory, directory=True)
            self.windows.verify(directory, directory=True)
        else:
            self.windows = None
            parent = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir())
            if os.environ.get("XDG_RUNTIME_DIR"):
                verify_private(parent, directory=True)
            directory = parent / f"shiying-engine-{os.getuid()}"
            directory.mkdir(exist_ok=True, mode=0o700)
            verify_private(directory, directory=True)
        self.path = directory / (root_key(root) + ".json")

    def read(self):
        if self.windows:
            self.windows.verify(self.path, directory=False)
        else:
            verify_private(self.path)
        with self.path.open("rb") as stream:
            return json.loads(stream.read(4096))

    def publish(self, identity):
        tmp = self.path.with_suffix("." + uuid4().hex)
        fd = (self.windows.create(tmp) if self.windows else
              os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(identity, stream)
                stream.flush()
                os.fsync(stream.fileno())
            for retry in range(10):
                try:
                    os.replace(tmp, self.path)
                    return
                except PermissionError:
                    if retry == 9:
                        raise
                    time.sleep(.025)
        finally:
            tmp.unlink(missing_ok=True)

    def remove(self, instance_id):
        try:
            if self.read().get("instanceId") == instance_id:
                self.path.unlink(missing_ok=True)
        except FileNotFoundError:
            pass


class LinuxSecrets:
    def __init__(self, directory):
        from cryptography.fernet import Fernet

        verify_private(directory, directory=True)
        self.directory = directory
        path = directory / "local.key"
        if not path.exists():
            self._write(path, Fernet.generate_key())
        verify_private(path)
        self.cipher = Fernet(path.read_bytes())

    @staticmethod
    def _write(path, data):
        fd, tmp = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, path)
        finally:
            Path(tmp).unlink(missing_ok=True)

    def transform(self, data, decrypt=False):
        return self.cipher.decrypt(data) if decrypt else self.cipher.encrypt(data)

    def write(self, name, value):
        self._write(self.directory / name, self.transform(value.encode("utf-8")))

    def read(self, name):
        path = self.directory / name
        if not path.exists():
            return ""
        verify_private(path)
        return self.transform(path.read_bytes(), decrypt=True).decode("utf-8")

    def clear(self, name):
        self.write(name, "")


def secret_store(directory):
    if os.name == "nt":
        from .platform_win.secrets import Secrets, transform
        return Secrets(directory), transform
    store = LinuxSecrets(directory)
    return store, store.transform


def system_route(url):
    if os.name == "nt":
        from .platform_win.proxy import system_route as windows_route
        return windows_route(url)
    from urllib.parse import urlsplit
    from urllib.request import getproxies_environment, proxy_bypass_environment

    from shared.engine.transport import proxy_url

    target = urlsplit(url)
    proxies = getproxies_environment()
    proxy = None if proxy_bypass_environment(target.netloc, proxies) else proxies.get(target.scheme) or proxies.get("all")
    return proxy_url(proxy) if proxy else None


def group_identity(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        if fields[0] != "Z" and int(fields[2]) == int(fields[3]) == pid:
            return [Path("/proc/sys/kernel/random/boot_id").read_text().strip(), int(fields[19])]
    except FileNotFoundError:
        pass
    return None


def signal_group(pid, kind):
    try:
        os.killpg(pid, kind)
    except ProcessLookupError:
        pass


def recover_worker_groups(root):
    if os.name == "nt":
        return
    directory = root / "worker-groups"
    directory.mkdir(mode=0o700, exist_ok=True)
    verify_private(directory, directory=True)
    for path in directory.glob("*.json"):
        if not path.stem.isdecimal():
            continue
        pid = int(path.stem)
        verify_private(path)
        identity = json.loads(path.read_bytes())
        if identity and identity == group_identity(pid):
            signal_group(pid, signal.SIGTERM)
            deadline = time.monotonic() + .8
            while identity == group_identity(pid) and time.monotonic() < deadline:
                time.sleep(.05)
            if identity == group_identity(pid):
                signal_group(pid, signal.SIGKILL)
        path.unlink(missing_ok=True)


def supervise_worker(fd, args):
    """The worker can still be reaped when the daemon dies without running its finally blocks."""
    parent_gone = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: parent_gone.set())

    def watch():
        with os.fdopen(fd, "rb") as pipe:
            pipe.read(1)
        parent_gone.set()

    threading.Thread(target=watch, daemon=True).start()
    child = subprocess.Popen(entry_args("--worker", *args))
    while child.poll() is None and not parent_gone.wait(.05):
        pass
    signal_group(os.getpid(), signal.SIGTERM)
    try:
        child.wait(timeout=.4)
    except subprocess.TimeoutExpired:
        pass
    # Any remaining media tools share this group, including grandchildren.
    signal_group(os.getpid(), signal.SIGKILL)
    return 1
