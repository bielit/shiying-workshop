"""Automation settings and input validation for the in-process API."""
import hmac
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from shared.engine.contracts import PRESETS
from shared.engine.errors import MediaError
from shared.engine.policy import X_HOSTS, normalize, parts

from ..repository import dump

MB = 1_000_000
POLICY_VERSION = 1
CONSOLE = "console"
RANGES = {
    "maxSizeMb": (50, 10, 500), "maxDurationSeconds": (600, 1, 7200),
    "reuseSeconds": (600, 0, 3600), "requestsPerMinute": (20, 1, 600),
    "keyPerMinute": (10, 1, 600), "callerPerMinute": (4, 1, 600),
    "maxConcurrent": (2, 1, 8), "callerConcurrent": (1, 1, 8),
    "ttlMinutes": (60, 1, 1440), "tempQuotaMb": (2048, 100, 51200),
}
DEFAULTS = {key: bounds[0] for key, bounds in RANGES.items()} | {
    "accepting": True, "allowMagnetIntake": False,
}
REJECTIONS = frozenset({
    "DURATION_EXCEEDED", "DURATION_UNKNOWN", "LIVE", "SIZE_UNACHIEVABLE",
    "FILE_TOO_LARGE", "SELECTION_REQUIRED", "DESTINATION",
})


def settings_values(values, *, persisted=False):
    if type(values) is not dict or not persisted and values.keys() - DEFAULTS.keys():
        raise MediaError("PARAMETER")
    output = DEFAULTS.copy() if persisted else {}
    for key, value in values.items():
        if key not in DEFAULTS:
            continue
        if key in ("accepting", "allowMagnetIntake"):
            valid = type(value) is bool
        else:
            _, low, high = RANGES[key]
            valid = type(value) is int and low <= value <= high
        if valid:
            output[key] = value
        elif not persisted:
            raise MediaError("PARAMETER")
    return output


def request(action, body, idem):
    common = {"url", "sourceType", "callerId", "waitSeconds"}
    fields = common | {"mediaId", "presetId", "maxSizeMb"} if action == "deliver" else common
    if type(body) is not dict or body.keys() - fields or "url" not in body:
        raise MediaError("PARAMETER")
    url = body["url"]
    if not isinstance(url, str) or not 1 <= len(url) <= 8192:
        raise MediaError("INVALID_URL")
    u = parts(url)
    url, index = normalize(url)
    if u.hostname.lower() not in X_HOSTS or url == body["url"]:
        host = u.hostname.lower()
        host = f"[{host}]" if ":" in host else host
        port = f":{u.port}" if u.port and (u.scheme, u.port) not in {("http", 80), ("https", 443)} else ""
        url = urlunsplit((u.scheme, host + port, u.path or "/", u.query, ""))
    if index:
        url += f"/video/{index}"
    source = body.get("sourceType", "media")
    caller = body.get("callerId", "")
    wait = body.get("waitSeconds", 5 if action == "inspect" else 0)
    if source not in ("media", "file") or type(wait) is not int or not 0 <= wait <= 15:
        raise MediaError("PARAMETER")
    if "callerId" in body and (not isinstance(caller, str) or not 1 <= len(caller) <= 80):
        raise MediaError("PARAMETER")
    if idem is not None:
        try:
            idem = str(UUID(idem))
        except (ValueError, AttributeError, TypeError):
            raise MediaError("PARAMETER") from None
    media = body.get("mediaId")
    preset = body.get("presetId", "mp4_chat" if source == "media" and action == "deliver" else None)
    size = body.get("maxSizeMb")
    if (source == "file" and {"mediaId", "presetId"} & body.keys()
            or "mediaId" in body and (not isinstance(media, str) or not 1 <= len(media) <= 256)
            or "presetId" in body and (not isinstance(preset, str) or preset not in PRESETS)
            or "maxSizeMb" in body and (type(size) is not int or not 10 <= size <= 500)):
        raise MediaError("PARAMETER")
    return url, {"action": action, "sourceType": source, "mediaId": media,
                 "presetId": preset, "maxSizeMb": size}, caller, idem, wait


def fingerprint(secret, domain, *fields):
    return hmac.digest(secret, dump([domain, *fields]).encode(), "sha256").hex()


def overlaps(left, right):
    left, right = Path(left).resolve(), Path(right).resolve()
    return left.is_relative_to(right) or right.is_relative_to(left)


def work_budget(operation, target):
    if operation in ("probe_file", "probe_url"):
        return 24 * MB
    if operation == "download_file":
        return target * 2 + 4 * MB
    return max(100 * MB, target * 5 + 24 * MB)

