"""Install and remove the pinned Windows torrent extension."""
import json
import os
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath
from threading import RLock, Thread

from shared.engine.download import Control, identity_encoding, response_length
from shared.engine.errors import MediaError
from shared.engine.probe import NO_WINDOW
from shared.engine.runtime_paths import SOURCE_ROOT, bundled
from shared.engine.transport import Transport

from .media_tools import retry_fs
from .platform_runtime import check_media_tree, checked_media_path, entry_args, process_command, system_route
from .repository import Conflict
from .torrent_runtime import PYD_MEMBER, VERSION, WHEEL_FILENAME, WHEEL_SHA256, WHEEL_SIZE, extract_wheel

WHEEL_URL = ("https://files.pythonhosted.org/packages/65/fc/"
             "67376d03365c9b9ff62872dd4c73714ad78d28091675f45a6c31cf9a3fe0/" + WHEEL_FILENAME)
EXTENSION = ("extensions", "torrent", VERSION)


class TorrentTools:
    def __init__(self, root, proxy=lambda: {"mode": "system"}, *, bundled_wheel=None,
                 lifecycle_lock=None, before_replace=None):
        self.root = Path(root).absolute()
        self.proxy = proxy
        self.bundled_wheel = (bundled("extensions/torrent/" + WHEEL_FILENAME)
                              if bundled_wheel is None else Path(bundled_wheel))
        self.lifecycle_lock = lifecycle_lock if lifecycle_lock is not None else RLock()
        self.before_replace = before_replace
        self.thread = self.control = None
        self.installing = self.closed = False
        self.stage, self.error, self.source = "idle", None, None
        self.received = 0

    def _bundled_available(self):
        try:
            info = self.bundled_wheel.lstat()
            return (stat.S_ISREG(info.st_mode) and info.st_size == WHEEL_SIZE
                    and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        except OSError:
            return False

    def _ready(self):
        try:
            checked_media_path(self.root, *EXTENSION, *PurePosixPath(PYD_MEMBER).parts, file=True)
            return True
        except OSError:
            return False

    def _installed_directory(self):
        try:
            return checked_media_path(self.root, *EXTENSION)
        except FileNotFoundError:
            return None

    def status(self, *, busy=False):
        with self.lifecycle_lock:
            ready = self._ready()
            try:
                installed = self._installed_directory() is not None
            except OSError:
                installed = False
            return {
                "ready": ready, "version": VERSION, "sha256": WHEEL_SHA256, "wheelSize": WHEEL_SIZE,
                "bundledAvailable": self._bundled_available(), "installing": self.installing,
                "stage": self.stage, "source": self.source, "error": self.error,
                "percent": self.received * 100 // WHEEL_SIZE if self.stage == "download" else None,
                "canUninstall": installed and not busy and not self.installing and not self.closed,
            }

    def start(self, online=False):
        if type(online) is not bool:
            raise ValueError("磁力扩展包安装选项无效")
        with self.lifecycle_lock:
            if not online and self._ready() and not self.installing and not self.closed:
                return self.status()
            if not online and self._bundled_available():
                return self._start("bundled", self.bundled_wheel)
            return self._start("online", None)

    def import_wheel(self, path):
        path = Path(path).absolute()
        if path.suffix.lower() != ".whl" or not path.is_file():
            raise ValueError("请选择本地 wheel 文件")
        with self.lifecycle_lock:
            return self._start("import", path)

    def _start(self, source, path):
        if self.closed or self.installing:
            raise Conflict("磁力扩展包正在安装或引擎正在关闭")
        if os.name != "nt":
            raise Conflict("磁力扩展包适用于 Windows")
        self.control = Control()
        self.installing, self.source, self.error = True, source, None
        self.received = 0
        self.stage = "download" if path is None else "extract"
        self.thread = Thread(target=self._install, args=(path,), name="torrent-extension", daemon=True)
        try:
            self.thread.start()
        except Exception:
            self.installing, self.stage = False, "failed"
            raise
        return self.status()

    def cancel(self):
        with self.lifecycle_lock:
            if self.installing and self.stage != "commit":
                self.control.stop(cancel=True)
                self.stage = "cancelling"

    def close(self):
        with self.lifecycle_lock:
            self.closed = True
            self.cancel()
            thread = self.thread
        if thread:
            thread.join()

    def _progress(self, stage):
        with self.lifecycle_lock:
            self.control.check()
            self.stage = stage

    def _download(self, archive):
        override = os.environ.get("SHIYING_TORRENT_WHEEL_URL")
        net = Transport(**self.proxy(), resolver=system_route, timeout=10, allow_loopback=bool(override))
        self.control.check()
        with (net.bounded_metadata(size=WHEEL_SIZE + 1, seconds=45), net.open(override or WHEEL_URL) as response,
              self.control.reading(response), archive.open("xb") as target):
            length = response_length(response)
            if (response.status != 200 or not identity_encoding(response)
                    or length not in (None, WHEEL_SIZE)
                    or not override and not response.url.startswith("https://")):
                raise ValueError("下载源返回的磁力扩展包无效")
            size = 0
            # read1 keeps each read bounded and lets us stop before touching a closed socket.
            while not response.raw.isclosed():
                self.control.check()
                response.sock.settimeout(min(net.timeout, response.budget.timeout()))
                block = response.raw.read1(min(128 * 1024, WHEEL_SIZE + 1 - size))
                if not block:
                    break
                size += len(block)
                if size > WHEEL_SIZE:
                    raise ValueError("磁力扩展包大小不符")
                target.write(block)
                self.received = size
            if size != WHEEL_SIZE:
                raise ValueError("磁力扩展包下载不完整")

    def _self_test(self, staging):
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        args = entry_args("--torrent-worker", "--self-test", "--data-dir", str(staging))
        with subprocess.Popen(process_command(args, env), cwd=SOURCE_ROOT, env=env,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              creationflags=NO_WINDOW) as process:
            deadline = time.monotonic() + 30
            try:
                while True:
                    self.control.check()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ValueError("磁力扩展包自检超时")
                    try:
                        stdout, _ = process.communicate(timeout=min(0.2, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()
        lines = stdout.splitlines()
        if process.returncode or len(lines) != 1:
            raise ValueError("磁力扩展包子进程自检失败")
        result = json.loads(lines[0])
        if (not isinstance(result, dict) or result.get("ok") is not True
                or result.get("qtLoaded") is not False or result.get("filePriorities") != [0, 4]):
            raise ValueError("磁力扩展包子进程自检结果无效")

    def _install(self, wheel):
        staging = previous = None
        stage, error = "failed", None
        try:
            checked_media_path(self.root)
            parent = self.root / "extensions"
            parent.mkdir(exist_ok=True)
            checked_media_path(self.root, "extensions")
            staging = Path(tempfile.mkdtemp(prefix=".torrent-staging-", dir=parent))
            previous = staging / "previous"
            if wheel is None:
                wheel = staging / WHEEL_FILENAME
                self._download(wheel)
            self._progress("extract")
            candidate = staging.joinpath(*EXTENSION)
            extract_wheel(wheel, candidate)
            self._progress("verify")
            self._self_test(staging)
            with self.lifecycle_lock:
                self._progress("commit")
                parent = self.root.joinpath(*EXTENSION[:-1])
                parent.mkdir(exist_ok=True)
                checked_media_path(self.root, *EXTENSION[:-1])
                target = self.root.joinpath(*EXTENSION)
                if os.path.lexists(target):
                    existing = check_media_tree(self.root, *EXTENSION)
                    if self.before_replace is not None:
                        self.before_replace()
                    retry_fs(lambda: existing.rename(previous))
                try:
                    retry_fs(lambda: candidate.rename(target))
                except BaseException:
                    if previous.exists():
                        retry_fs(lambda: previous.rename(target))
                    raise
                stage = "installed"
        except Exception as exc:
            if self.control.event.is_set():
                stage = "cancelled"
            elif isinstance(exc, (ValueError, Conflict)):
                error = str(exc)
            elif isinstance(exc, MediaError):
                error = exc.code
            else:
                error = "磁力扩展包安装失败，请检查网络、代理或数据目录权限"
        finally:
            try:
                if staging is not None:
                    if stage == "installed" or not previous.exists():
                        checked = check_media_tree(self.root, "extensions", staging.name)
                        retry_fs(lambda: shutil.rmtree(checked))
                    else:
                        error = "无法回滚旧扩展包，旧版本保留在 " + str(previous)
            except OSError:
                error = "无法清理磁力扩展包临时目录"
            finally:
                with self.lifecycle_lock:
                    self.stage, self.error, self.installing = stage, error, False

    def uninstall(self, *, busy, before_remove=None):
        with self.lifecycle_lock:
            if busy or self.installing or self.closed:
                raise Conflict("磁力扩展包正在使用、安装或关闭")
            if self._installed_directory() is None:
                raise Conflict("磁力扩展包未安装")
            path = check_media_tree(self.root, *EXTENSION)
            if before_remove is not None:
                before_remove()
                path = check_media_tree(self.root, *EXTENSION)
            retry_fs(lambda: shutil.rmtree(path))
            if not any(path.parent.iterdir()):
                retry_fs(path.parent.rmdir)
            self.stage, self.source, self.error = "uninstalled", None, None
