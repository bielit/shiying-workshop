import json
import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "contracts"
VERSION = "v1"


def read(name):
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


def load():
    manifest = read("manifest.json")
    expected = {"presets.v1.json", "errors.zh-CN.json", "events.v1.schema.json",
                "job.v1.schema.json", "lan-v1.openapi.json"}
    if manifest["version"] != VERSION or set(manifest["files"]) != expected:
        raise ValueError("请更新拾影工坊")
    if any(hashlib.sha256((ROOT/name).read_bytes()).hexdigest()!=manifest.get("sha256",{}).get(name)
           for name in expected):
        raise ValueError("契约文件不完整，请更新拾影工坊")
    documents = {name: read(name) for name in expected}
    presets = documents["presets.v1.json"]
    errors = documents["errors.zh-CN.json"]
    if (presets["version"] != VERSION or errors["version"] != VERSION
            or len({p["id"] for p in presets["presets"]}) != 6
            or any(not {"message","retryable","action","number"} <= row.keys()
                   for row in errors["errors"].values())):
        raise ValueError("契约内容不完整")
    return presets, errors["errors"]


SPEC, ERRORS = load()
PRESETS = {row["id"]: row for row in SPEC["presets"]}

