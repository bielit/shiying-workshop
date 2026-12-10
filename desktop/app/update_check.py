"""Read-only release update checker for Shiying Workshop."""
import json
import re
from urllib.parse import urlsplit

from shared.engine.errors import MediaError
from shared.engine.transport import Transport

PROJECT_URL = "https://github.com/bielit/shiying-workshop"
RELEASES_URL = f"{PROJECT_URL}/releases"
LATEST_RELEASE_API = "https://api.github.com/repos/bielit/shiying-workshop/releases/latest"
MAX_RESPONSE_BYTES = 256 * 1024
VERSION_RE = re.compile(r"^\s*[vV]?(\d+(?:\.\d+){1,3})")


def parse_version(value):
    match = VERSION_RE.match(str(value or ""))
    if not match:
        return ()
    parts = [int(item) for item in match.group(1).split(".")]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def is_newer_version(latest, current):
    latest_parts = parse_version(latest)
    current_parts = parse_version(current)
    if not latest_parts or not current_parts:
        return False
    width = max(len(latest_parts), len(current_parts))
    return (latest_parts + (0,) * (width - len(latest_parts))
            > current_parts + (0,) * (width - len(current_parts)))


def safe_release_url(value):
    text = str(value or "").strip()
    if not text:
        return RELEASES_URL
    parsed = urlsplit(text)
    if (parsed.scheme == "https" and parsed.hostname == "github.com"
            and parsed.path.startswith("/bielit/shiying-workshop/")):
        return text
    return RELEASES_URL


def summarize_notes(body, limit=360):
    lines = [line.strip() for line in str(body or "").splitlines() if line.strip()]
    text = "\n".join(lines)
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def parse_release_payload(raw, current_version):
    if not isinstance(raw, dict):
        raise ValueError("更新信息格式异常，请稍后重试。")
    tag = str(raw.get("tag_name") or raw.get("name") or "").strip()
    latest = tag.lstrip("vV").strip()
    if not parse_version(latest):
        raise ValueError("未能识别最新版本号，请打开项目主页查看。")
    published = str(raw.get("published_at") or "")[:10]
    return {
        "currentVersion": str(current_version or "").lstrip("vV").strip(),
        "latestVersion": latest,
        "hasUpdate": is_newer_version(latest, current_version),
        "publishedDate": published,
        "notes": summarize_notes(raw.get("body") or ""),
        "releaseUrl": safe_release_url(raw.get("html_url")),
        "projectUrl": PROJECT_URL,
    }


def check_latest_release(current_version, proxy, *, transport_cls=Transport, allow_fake_ip=True):
    transport = transport_cls(proxy, timeout=8.0, allow_fake_ip=allow_fake_ip)
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"ShiyingWorkshop/{current_version or '0.0.0'}",
    }
    try:
        response = transport.open(LATEST_RELEASE_API, headers=headers, method="GET", timeout=8.0)
    except (MediaError, OSError, ValueError) as exc:
        raise ValueError("暂时无法连接更新服务器，请检查网络或代理设置，也可以直接打开项目主页查看。") from exc
    try:
        status = getattr(response, "status", 0)
        if status == 404:
            raise ValueError("暂未找到已发布的线上版本，请打开项目主页查看。")
        if status != 200:
            raise ValueError(f"更新服务器暂时不可用（状态 {status}），请稍后重试。")
        payload = response.read(MAX_RESPONSE_BYTES + 1)
    except (MediaError, OSError) as exc:
        raise ValueError("读取更新信息超时或中断，请稍后重试。") from exc
    finally:
        response.close()
    if len(payload) > MAX_RESPONSE_BYTES:
        raise ValueError("更新信息体积异常，请直接打开项目主页查看。")
    try:
        data = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("更新信息解析失败，请稍后重试。") from exc
    return parse_release_payload(data, current_version)
