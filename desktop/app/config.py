import json
import os
from copy import deepcopy
from pathlib import Path
from threading import RLock

from shared.engine.download import FILE_GROUPS, file_extension
from shared.engine.runtime_paths import APP_DIR, FROZEN, SOURCE_ROOT, bundled

DESKTOP = APP_DIR
ROOT = APP_DIR if FROZEN else SOURCE_ROOT
DATA = DESKTOP / "data"
FFMPEG = bundled("bin/ffmpeg.exe" if FROZEN else "desktop/runtime/bin/ffmpeg.exe")
FFPROBE = bundled("bin/ffprobe.exe" if FROZEN else "desktop/runtime/bin/ffprobe.exe")
SETTINGS = DATA / "settings.json"
DEFAULTS = {"destination": str(DATA / "downloads"), "proxyMode": "system",
            "proxyAddress": "", "lanHost": "", "lanPort": 8765, "themeMode": "system",
            "openMode": "system", "openApps": {"video": "", "audio": "", "file": ""},
            "downloadThreads": 8, "downloadRetries": 5, "autoSortBySuffix": True,
            "savedPathId": "default",
            "savedPaths": [{"id": "default", "name": "默认下载目录", "path": str(DATA / "downloads")}],
            "suffixRules": [
                {"id": str(index), "name": name, "extensions": extensions.split(),
                 "targetPath": "", "subfolder": name}
                for index, (name, extensions) in enumerate(FILE_GROUPS.items(), 1)
            ] + [{"id": "other", "name": "其他", "extensions": ["*"],
                  "targetPath": "", "subfolder": "其他"}]}


THEME_MODES = {"system": "跟随系统", "dark": "深色模式", "light": "浅色模式"}
OPEN_MODES = {"system": "跟随系统默认应用", "ask": "每次打开时选择方式", "custom": "使用下方指定程序"}


def windows_dark_theme():
    try:
        import winreg
        path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except (ImportError, OSError):
        return None


class Settings:
    def __init__(self, path=SETTINGS):
        self.path = path
        self.lock = RLock()
        self.data = deepcopy(DEFAULTS)
        persisted = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
        self.data.update(persisted)
        if not path.is_file() or "savedPaths" not in persisted:
            self.data["savedPaths"][0]["path"] = self.data["destination"]
        for key, low, high in (("downloadThreads", 1, 16), ("downloadRetries", 0, 10)):
            value = self.data[key]
            if type(value) is not int or not low <= value <= high:
                self.data[key] = DEFAULTS[key]
        if self.data["themeMode"] not in THEME_MODES:
            self.data["themeMode"] = "system"
        if not isinstance(self.data["openMode"], str) or self.data["openMode"] not in OPEN_MODES:
            self.data["openMode"] = "system"
        apps = self.data["openApps"]
        apps = apps if isinstance(apps, dict) else {}
        self.data["openApps"] = {
            key: value if isinstance(value := apps.get(key), str) else "" for key in DEFAULTS["openApps"]
        }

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


def prepare_data():
    for name in ("secrets", "work", "covers", "logs", "downloads"):
        (DATA / name).mkdir(parents=True, exist_ok=True)
