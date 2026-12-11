"""Read-only release update checker for Zhicun."""
import json
import re
from urllib.error import HTTPError
from urllib.parse import urlsplit

from shared.engine.errors import MediaError
from shared.engine.transport import Transport

from .platform_runtime import system_route

PROJECT_URL = "https://github.com/bielit/zhicun"
RELEASES_URL = f"{PROJECT_URL}/releases"
LATEST_RELEASE_API = "https://api.github.com/repos/bielit/zhicun/releases/latest"
MAX_RESPONSE_BYTES = 256 * 1024
VERSION_RE = re.compile(
    r"[vV]?([0-9]{1,10}(?:\.[0-9]{1,10}){1,3})"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
RELEASE_PATH = re.compile(r"/bielit/zhicun/releases(?:/[A-Za-z0-9._~+\-]+)*/?")
MAX_VERSION_NUMBER = 2**31 - 1


def _version(value):
    match = VERSION_RE.fullmatch(str(value or "").strip())
    if not match:
        return None
    parts = [int(item) for item in match.group(1).split(".")]
    if any(item > MAX_VERSION_NUMBER for item in parts):
        return None
    suffix = []
    if match.group(2):
        for identifier in match.group(2).split("."):
            if identifier.isdigit():
                if (len(identifier) > 10 or int(identifier) > MAX_VERSION_NUMBER
                        or len(identifier) > 1 and identifier.startswith("0")):
                    return None
                suffix.append((0, int(identifier)))
            else:
                suffix.append((1, identifier))
    return tuple(parts), tuple(suffix)


def parse_version(value):
    parsed = _version(value)
    if parsed is None:
        return ()
    parts, _ = parsed
    return parts + (0,) * (3 - len(parts))


def is_newer_version(latest, current):
    left, right = _version(latest), _version(current)
    if left is None or right is None:
        return False
    def precedence(parsed):
        parts, suffix = parsed
        return parts + (0,) * (4 - len(parts)), not suffix, suffix

    return precedence(left) > precedence(right)


def safe_release_url(value):
    text = str(value or "").strip()
    if not text or any(ord(char) < 32 or char == "\\" for char in text):
        return RELEASES_URL
    try:
        parsed = urlsplit(text)
        if (parsed.scheme == "https" and parsed.netloc.lower() in ("github.com", "github.com:443")
                and RELEASE_PATH.fullmatch(parsed.path)
                and not {".", ".."}.intersection(parsed.path.split("/"))):
            return text
    except ValueError:
        pass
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
    if not parse_version(tag):
        raise ValueError("未能识别最新版本号，请打开项目主页查看。")
    published = str(raw.get("published_at") or "")[:10]
    return {
        "currentVersion": re.sub(r"^[vV]", "", str(current_version or "").strip()),
        "latestVersion": re.sub(r"^[vV]", "", tag),
        "hasUpdate": is_newer_version(tag, current_version),
        "publishedDate": published,
        "notes": summarize_notes(raw.get("body") or ""),
        "releaseUrl": safe_release_url(raw.get("html_url")),
        "projectUrl": PROJECT_URL,
    }


def check_latest_release(current_version, mode, url=None, *, allow_fake_ip=True):
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"Zhicun/{current_version or '0.0.0'}",
    }
    try:
        transport = Transport(mode, url, resolver=system_route, timeout=8.0, allow_fake_ip=allow_fake_ip)
        response = transport.open(LATEST_RELEASE_API, headers=headers, method="GET", timeout=8.0)
    except HTTPError as exc:
        exc.close()
        if exc.code == 404:
            raise ValueError("暂未找到已发布的线上版本，请打开项目主页查看。") from exc
        raise ValueError(f"更新服务器暂时不可用（状态 {exc.code}），请稍后重试。") from exc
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
