"""Keep installed resources separate from the writable portable directory."""
import json
import re
import sys
from pathlib import Path

FROZEN = getattr(sys, "frozen", False)
SOURCE_ROOT = Path(__file__).resolve().parents[2]
APP_DIR = Path(sys.executable).resolve().parent if FROZEN else SOURCE_ROOT / "desktop"
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR)) if FROZEN else SOURCE_ROOT


def bundled(relative):
    path = BUNDLE_DIR / relative
    return APP_DIR / relative if FROZEN and not path.exists() else path


def read_product_version():
    path = bundled("version.json")
    if not path.is_file():
        raise FileNotFoundError(f"缺少产品版本资源：{path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(data, dict) or not isinstance(data.get("version"), str)
            or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", data["version"])
            or type(data.get("versionCode")) is not int or data["versionCode"] < 1):
        raise ValueError(f"产品版本资源无效：{path}")
    return data
