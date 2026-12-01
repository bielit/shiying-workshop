"""Keep installed resources separate from the writable portable directory."""
import sys
from pathlib import Path

FROZEN = getattr(sys, "frozen", False)
SOURCE_ROOT = Path(__file__).resolve().parents[2]
APP_DIR = Path(sys.executable).resolve().parent if FROZEN else SOURCE_ROOT / "desktop"
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR)) if FROZEN else SOURCE_ROOT


def bundled(relative):
    path = BUNDLE_DIR / relative
    return APP_DIR / relative if FROZEN and not path.exists() else path
