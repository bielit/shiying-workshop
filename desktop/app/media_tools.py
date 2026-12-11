"""Manage the portable Windows media extension on behalf of the engine."""
import errno
import hashlib
import os
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath
from threading import RLock, Thread
from zipfile import BadZipFile, ZipFile

from shared.engine.download import Control, identity_encoding, response_length
from shared.engine.errors import MediaError
from shared.engine.probe import NO_WINDOW
from shared.engine.transport import Transport

from .config import find_media_tools, tool_names
from .platform_runtime import check_media_tree, checked_media_path, system_route
from .repository import Conflict


ARCHIVE = "ffmpeg-9.1-essentials_build.zip"
SOURCES = (f"https://github.com/GyanD/codexffmpeg/releases/download/9.1/{ARCHIVE}",
           f"https://www.gyan.dev/ffmpeg/builds/packages/{ARCHIVE}")
ARCHIVE_SHA256 = "b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd"
MAX_ARCHIVE = 192 * 1024**2
MAX_EXECUTABLE = 160 * 1024**2
EXECUTABLES = ("ffmpeg.exe", "ffprobe.exe")
SOURCE_LABELS = {
    "bundled": "已内置（完整离线版）",
    "extension": "已安装（扩展包）",
    "system": "已复用本机系统工具",
    "missing": "未安装（轻量按需版）",
}


def validate_executable(path, control):
    with path.open("rb") as stream:
        header = stream.read(64)
        if len(header) != 64 or header[:2] != b"MZ":
            raise ValueError("扩展包中的程序不是 Windows x64 可执行文件。")
        stream.seek(struct.unpack_from("<I", header, 60)[0])
        pe = stream.read(26)
        if (len(pe) != 26 or pe[:6] != b"PE\0\0\x64\x86"
                or pe[24:] != b"\x0b\x02" or not pe[22] & 2 or pe[23] & 0x20):
            raise ValueError("扩展包中的程序不是 Windows x64 可执行文件。")

    def run(*args):
        control.check()
        try:
            return subprocess.run([str(path), *args], cwd=path.parent, stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, errors="replace", check=True,
                                  creationflags=NO_WINDOW, timeout=12).stdout
        except (subprocess.SubprocessError, OSError) as exc:
            raise ValueError(f"{path.name} 无法运行。") from exc

    if not run("-version").startswith(path.stem + " version "):
        raise ValueError(f"{path.name} 版本校验未通过。")
    if path.name == EXECUTABLES[0]:
        encoders = run("-hide_banner", "-encoders")
        if not all(re.search(rf"(?m)^\s*[VA]\S{{5}}\s+{name}\s", encoders)
                   for name in ("libx264", "aac", "libmp3lame")):
            raise ValueError("扩展包缺少所需的音视频编码器。")


def retry_fs(action, *, attempts=15, delay=0.15):
    for attempt in range(attempts):
        try:
            return action()
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(delay)
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (5, 32, 145) or attempt == attempts - 1:
                raise
            time.sleep(delay)


def extract_programs(archive, bin_dir, control):
    with ZipFile(archive) as zipped:
        members = {}
        for member in zipped.infolist():
            name = PurePosixPath(member.filename)
            if name.name not in EXECUTABLES or name.parent.name != "bin":
                continue
            mode = stat.S_IFMT(member.external_attr >> 16)
            if (name.is_absolute() or ".." in name.parts or "\\" in member.filename
                    or name.name in members or mode not in (0, stat.S_IFREG)
                    or not 0 < member.file_size <= MAX_EXECUTABLE):
                raise ValueError("扩展包内的程序路径或大小无效。")
            members[name.name] = member
        if set(members) != set(EXECUTABLES):
            raise ValueError("扩展包缺少所需的两个程序。")
        for name, member in members.items():
            with zipped.open(member) as source, (bin_dir / name).open("xb") as target:
                while block := source.read(1024**2):
                    control.check()
                    target.write(block)


class MediaTools:
    def __init__(self, root, proxy):
        self.root, self.proxy = root, proxy
        self.lock = RLock()
        self.thread = None
        self.control = None
        self.installing = False
        self.percent = None
        self.stage = "idle"
        self.message = ""
        self.error = None

    def status(self, *, busy=False):
        with self.lock:
            source, ffmpeg, ffprobe = find_media_tools(self.root)
            return {"ready": source != "missing", "source": source, "sourceLabel": SOURCE_LABELS[source],
                    "ffmpeg": str(ffmpeg) if ffmpeg else None, "ffprobe": str(ffprobe) if ffprobe else None,
                    "installing": self.installing, "percent": self.percent, "stage": self.stage,
                    "message": self.message, "error": self.error,
                    "canUninstall": source == "extension" and not busy and not self.installing}

    def _progress(self, stage, message, percent=None):
        with self.lock:
            self.stage, self.message, self.percent = stage, message, percent

    def start(self):
        with self.lock:
            if self.installing or self.status()["ready"]:
                return
            if os.name != "nt":
                raise Conflict("此扩展包适用于 Windows，请安装当前系统的音视频工具。")
            self.control = Control()
            self.installing, self.error = True, None
            self._progress("download", "正在连接扩展包下载源……")
            self.thread = Thread(target=self._install, name="media-extension", daemon=True)
            self.thread.start()

    def cancel(self):
        with self.lock:
            if self.installing and self.stage != "commit":
                self.control.stop(True)
                self._progress("cancelling", "正在取消安装……")

    def close(self):
        self.cancel()
        if self.thread:
            self.thread.join(timeout=15)

    def _download(self, url, archive, expected, *, override):
        net = Transport(**self.proxy(), resolver=system_route, timeout=30, allow_loopback=override)
        self.control.check()
        checksum = hashlib.sha256()
        with net.open(url) as response, self.control.reading(response), archive.open("wb") as out:
            length = response_length(response)
            if (response.status != 200 or not identity_encoding(response)
                    or (length is not None and not 0 < length <= MAX_ARCHIVE)
                    or (not override and not response.url.startswith("https://"))):
                raise ValueError("下载源返回的扩展包无效。")
            done = 0
            percent = None
            self._progress("download", "正在下载音视频扩展包……", 0 if length else None)
            while True:
                self.control.check()
                block = response.read(128 * 1024)
                if not block:
                    break
                done += len(block)
                if done > MAX_ARCHIVE:
                    raise ValueError("扩展包超过允许的下载大小。")
                out.write(block)
                checksum.update(block)
                current = int(done * 100 / length) if length else None
                if current != percent:
                    percent = current
                    self._progress("download", "正在下载音视频扩展包……", min(percent, 100))
        if not done or (length is not None and done != length):
            raise ValueError("扩展包下载不完整。")
        if expected and checksum.hexdigest() != expected:
            raise ValueError("扩展包 SHA-256 校验未通过。")

    def _install(self):
        stage = None
        keep_stage = False
        outcome, message, percent, error = "failed", "扩展包安装失败，可重试。", None, None
        try:
            parent = self.root / "extensions"
            parent.mkdir(exist_ok=True)
            checked_media_path(self.root, "extensions")
            stage = Path(tempfile.mkdtemp(prefix=".staging-", dir=parent))
            archive = stage / "package.zip"
            override = os.environ.get("SHIYING_FFMPEG_EXTENSION_URL")
            for index, url in enumerate((override,) if override else SOURCES):
                try:
                    self._download(url, archive, None if override else ARCHIVE_SHA256, override=bool(override))
                    break
                except Exception:
                    self.control.check()
                    if override or index == len(SOURCES) - 1:
                        raise
                    self._progress("download", "正在切换扩展包下载源……")
            self._progress("extract", "正在解压音视频组件……", 100)
            candidate = stage / "candidate"
            bin_dir = candidate / "bin"
            bin_dir.mkdir(parents=True)
            extract_programs(archive, bin_dir, self.control)
            self._progress("verify", "正在验证程序及编码器……", 100)
            for name in EXECUTABLES:
                validate_executable(bin_dir / name, self.control)
            with self.lock:
                self.control.check()
                self._progress("commit", "正在启用扩展包……", 100)
                target = parent / "ffmpeg"
                checked_media_path(self.root, "extensions", stage.name, "candidate", "bin")
                if os.path.lexists(target):
                    existing = checked_media_path(self.root, "extensions", "ffmpeg")
                    (existing / "bin").mkdir(exist_ok=True)
                    target_bin = checked_media_path(self.root, "extensions", "ffmpeg", "bin")
                    previous = stage / "previous"
                    previous.mkdir()
                    backups = [checked_media_path(self.root, "extensions", "ffmpeg", "bin", name, file=True)
                               for name in EXECUTABLES if os.path.lexists(target_bin / name)]
                    replaced, installed = [], []
                    try:
                        for path in backups:
                            retry_fs(lambda: path.rename(previous / path.name))
                            replaced.append(path)
                        for name in EXECUTABLES:
                            path = target_bin / name
                            retry_fs(lambda: (bin_dir / path.name).rename(path))
                            installed.append(path)
                    except OSError:
                        keep_stage = True
                        for path in installed:
                            retry_fs(lambda: path.rename(bin_dir / path.name))
                        for path in replaced:
                            retry_fs(lambda: (previous / path.name).rename(path))
                        keep_stage = False
                        raise
                else:
                    retry_fs(lambda: candidate.rename(target))
            outcome, message, percent = "installed", "音视频扩展包已安装。", 100
        except Exception as exc:
            if self.control.event.is_set():
                outcome, message = "cancelled", "已取消安装。"
            elif isinstance(exc, (ValueError, MediaError)):
                error = str(exc)
            elif isinstance(exc, BadZipFile):
                error = "下载的 ZIP 无法读取。"
            else:
                error = "无法下载或写入扩展包，请检查网络、代理及数据目录权限。"
        finally:
            if stage is not None and not keep_stage:
                try:
                    stage_tree = check_media_tree(self.root, "extensions", stage.name)
                    retry_fs(lambda: shutil.rmtree(stage_tree))
                except OSError:
                    if outcome != "installed":
                        error = "未能清理扩展包临时目录，请检查数据目录权限。"
            with self.lock:
                self.installing, self.error = False, error
                self._progress(outcome, message, percent)

    def uninstall(self, *, busy):
        with self.lock:
            if not self.status(busy=busy)["canUninstall"]:
                raise Conflict("扩展包未就绪或正在使用。")
            paths = [checked_media_path(self.root, "extensions", "ffmpeg", "bin", name, file=True)
                     for name in tool_names()]
            for path in paths:
                retry_fs(path.unlink)
            for directory in (paths[0].parent, paths[0].parent.parent):
                try:
                    directory.rmdir()
                except OSError as exc:
                    if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST) and getattr(exc, "winerror", None) != 145:
                        raise
            self.error = None
            self._progress("uninstalled", "音视频扩展包已卸载。")
