import json
import os
import shutil
from copy import deepcopy
from pathlib import Path
from threading import RLock
from urllib.parse import urlsplit

from shared.engine.download import file_extension
from shared.engine.file_types import FILE_GROUPS
from shared.engine.runtime_paths import APP_DIR, BUNDLE_DIR, FROZEN, SOURCE_ROOT

from .automation.rules import settings_values
from .repository import Conflict

DESKTOP = APP_DIR
ROOT = APP_DIR if FROZEN else SOURCE_ROOT
DEFAULT_DOWNLOAD_FOLDER = "直存"
TORRENT_DEFAULTS = {
    "torrentSeedMode": "moderate", "torrentShareRatio": 1.0, "torrentSeedMinutes": 30,
    "torrentUploadLimitKbps": 1500, "torrentDownloadLimitKbps": 0, "torrentPort": 0,
    "torrentUseProxy": False, "torrentTrackers": [], "torrentTrackersUpdatedAt": None,
}
TORRENT_FALLBACK_TRACKERS = (
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
)
TORRENT_MAX_LIMIT_KBPS = 1_000_000
DEFAULTS = {"proxyMode": "system",
            "proxyAddress": "", "lanHost": "", "lanPort": 8765, "themeMode": "system",
            "openMode": "system", "openApps": {"video": "", "audio": "", "file": ""},
            "downloadThreads": 8, "downloadRetries": 5, "autoSortBySuffix": True,
            "savedPathId": "default",
            "savedPaths": [{"id": "default", "name": "默认下载目录", "path": ""}],
            "closeMode": "ask",
            "suffixRules": [
                {"id": str(index), "name": name, "extensions": extensions.split(),
                 "targetPath": "", "subfolder": name}
                for index, (name, extensions) in enumerate(FILE_GROUPS.items(), 1)
            ] + [{"id": "other", "name": "其他", "extensions": ["*"],
                  "targetPath": "", "subfolder": "其他"}]} | TORRENT_DEFAULTS


THEME_MODES = {"system": "跟随系统", "dark": "深色模式", "light": "浅色模式"}
OPEN_MODES = {"system": "跟随系统默认应用", "ask": "每次打开时选择方式", "custom": "使用下方指定程序"}
CLOSE_MODES = {"ask": "每次询问", "background": "关闭窗口并保留后台引擎", "stop": "退出并停止后台引擎"}


def valid_torrent_port(value):
    return type(value) is int and (value == 0 or 1024 <= value <= 65535)


def valid_tracker(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 2048 or "\\" in value
            or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)):
        return False
    try:
        url = urlsplit(value)
        return (url.scheme in ("udp", "http", "https") and bool(url.hostname)
                and url.username is None and not url.fragment
                and (url.port is None and url.scheme != "udp" or bool(url.port)))
    except ValueError:
        return False


def torrent_settings(changes, *, persisted=False):
    validators = {
        "torrentSeedMode": lambda v: v in ("stop", "moderate", "forever"),
        "torrentShareRatio": lambda v: type(v) in (int, float) and 0.1 <= v <= 100.0,
        "torrentSeedMinutes": lambda v: type(v) is int and 1 <= v <= 43200,
        "torrentUploadLimitKbps": lambda v: type(v) is int and 0 <= v <= TORRENT_MAX_LIMIT_KBPS,
        "torrentDownloadLimitKbps": lambda v: type(v) is int and 0 <= v <= TORRENT_MAX_LIMIT_KBPS,
        "torrentPort": valid_torrent_port,
        "torrentUseProxy": lambda v: type(v) is bool,
        "torrentTrackers": lambda v: type(v) is list and all(valid_tracker(url) for url in v),
        "torrentTrackersUpdatedAt": lambda v: v is None or type(v) in (int, float) and 0 <= v < float("inf"),
    }
    checked = deepcopy(TORRENT_DEFAULTS) if persisted else {}
    for key in changes.keys() & TORRENT_DEFAULTS.keys():
        value = changes[key]
        if validators[key](value):
            checked[key] = deepcopy(value)
        elif not persisted:
            raise ValueError(f"磁力设置无效（{key}）")
    return checked


def data_dir(override=None):
    return Path(override or os.environ.get("SHIYING_DATA_DIR") or DESKTOP / "data").expanduser().resolve()


def media_tool(name):
    _, ffmpeg, ffprobe = find_media_tools(data_dir())
    return {"ffmpeg": ffmpeg, "ffprobe": ffprobe}[name]


def bundled_media_bin():
    return BUNDLE_DIR / "bin" if FROZEN else DESKTOP / "runtime" / "bin"


def tool_names():
    return ("ffmpeg.exe", "ffprobe.exe") if os.name == "nt" else ("ffmpeg", "ffprobe")


def find_media_tools(root):
    from .platform_runtime import checked_media_path

    def pair(paths):
        return all(path and path.is_absolute() and path.is_file() and os.access(path, os.X_OK) for path in paths)

    names = tool_names()
    packaged = tuple(bundled_media_bin() / name for name in names)
    if pair(packaged):
        return ("bundled", *packaged)
    extension = []
    try:
        for name in names:
            extension.append(checked_media_path(root, "extensions", "ffmpeg", "bin", name, file=True))
        if pair(extension):
            return ("extension", *extension)
    except OSError:
        pass
    system = tuple(Path(value).resolve() if value else None
                   for name in ("ffmpeg", "ffprobe")
                   for value in (shutil.which(name) if os.name == "nt" else
                                 os.environ.get("SHIYING_" + name.upper()) or shutil.which(name),))
    if pair(system):
        return ("system", *system)
    return ("missing", None, None)


def __getattr__(name):
    # The offline acceptance script also uses these resource names.
    if name == "DATA":
        return data_dir()
    if name in ("FFMPEG", "FFPROBE"):
        return media_tool(name.lower())
    raise AttributeError(name)


def windows_dark_theme():
    return _windows_dark_theme("AppsUseLightTheme")


def windows_dark_taskbar():
    return _windows_dark_theme("SystemUsesLightTheme")


def _windows_dark_theme(value_name):
    try:
        import winreg
        path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            value, kind = winreg.QueryValueEx(key, value_name)
            return value == 0 if kind == winreg.REG_DWORD and value in (0, 1) else None
    except (ImportError, OSError):
        return None


class SettingValues:
    def get(self, key):
        with self.lock:
            return self.data[key]

    def file_destination(self, filename, override_path=None):
        with self.lock:
            paths = {row["id"]: row["path"] for row in self.data["savedPaths"]}
            base = paths.get(self.data["savedPathId"], self.data["destination"])
            if override_path is not None:
                return None, Path(paths.get(override_path, override_path)).resolve()
            if self.data["autoSortBySuffix"]:
                extension = file_extension(filename)
                rules = self.data["suffixRules"]
                rule = next((r for r in rules if extension in r["extensions"]), None)
                if rule is None:
                    rule = next((r for r in rules if "*" in r["extensions"]), None)
                if rule is not None:
                    target = rule["targetPath"]
                    folder = Path(paths.get(target, target or base))
                    return rule["name"], (folder / relative_folder(rule["subfolder"])).resolve()
            return None, Path(base).resolve()

    def default_file_directory(self):
        with self.lock:
            return next((Path(row["path"]) for row in self.data["savedPaths"]
                         if row["id"] == self.data["savedPathId"]), Path(self.data["destination"]))

    def resolve_file_destination(self, filename, override_path=None):
        return self.file_destination(filename, override_path)[1]


class Settings(SettingValues):
    def __init__(self, path=None):
        self.path = path = Path(path) if path is not None else data_dir() / "settings.json"
        self.lock = RLock()
        self.data = deepcopy(DEFAULTS)
        self.data["destination"] = str(path.parent / DEFAULT_DOWNLOAD_FOLDER)
        persisted = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
        self.data.update(persisted)
        self.data.update(torrent_settings(persisted, persisted=True))
        if "savedPaths" not in persisted:
            self.data["savedPaths"][0]["path"] = self.data["destination"]
        for key, low, high in (("downloadThreads", 1, 16), ("downloadRetries", 0, 10)):
            value = self.data[key]
            if type(value) is not int or not low <= value <= high:
                self.data[key] = DEFAULTS[key]
        for key, modes in (("themeMode", THEME_MODES), ("openMode", OPEN_MODES), ("closeMode", CLOSE_MODES)):
            if not isinstance(self.data[key], str) or self.data[key] not in modes:
                self.data[key] = "ask" if key == "closeMode" else "system"
        apps = self.data["openApps"]
        apps = apps if isinstance(apps, dict) else {}
        self.data["openApps"] = {
            key: value if isinstance(value := apps.get(key), str) else "" for key in DEFAULTS["openApps"]
        }
        stored = self.data.get("automationSettings")
        self.data["automationSettings"] = settings_values(stored if isinstance(stored, dict) else {}, persisted=True)
        revision = self.data.get("settingsRevision", 0)
        self.data["settingsRevision"] = revision if type(revision) is int and revision >= 0 else 0

    def automation(self):
        with self.lock:
            return self.data["automationSettings"].copy() | {"settingsRevision": self.data["settingsRevision"]}

    def update_automation(self, changes, expected):
        validated = settings_values(changes)
        with self.lock:
            current = self.data["settingsRevision"]
            if type(expected) is not int or expected != current:
                raise Conflict("护栏配置已更新，请刷新后重试")
            self.update(automationSettings=self.data["automationSettings"] | validated, settingsRevision=current + 1)
            return self.automation()

    def update(self, **changes):
        with self.lock:
            data = self.data | changes
            tmp = self.path.with_suffix(".pending")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
            self.data = data


def relative_folder(value):
    normalized = value.replace(chr(92), "/")
    segments = normalized.split("/") if normalized else []
    if any(not part or part in (".", "..") or part.endswith((".", " "))
           or any(ch in '<>:"|?*' or ord(ch) < 32 for ch in part) for part in segments):
        raise ValueError("请输入有效的相对子目录。")
    return Path(*segments)


def prepare_data(root=None):
    root = data_dir(root)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in ("secrets", "work", "covers", "logs", DEFAULT_DOWNLOAD_FOLDER):
        (root / name).mkdir(exist_ok=True, mode=0o700)
