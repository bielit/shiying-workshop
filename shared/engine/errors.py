import errno
import re
import socket
import ssl
from urllib.error import URLError
from urllib.parse import quote, quote_plus, urlsplit

from .contracts import ERRORS


class MediaError(Exception):
    def __init__(self, code, **details):
        self.code = code
        self.details = details
        super().__init__(ERRORS[code]["message"])


def diagnostic_host(url):
    try:
        host = urlsplit(url).hostname or ""
    except (TypeError, ValueError):
        return ""
    return host if re.fullmatch(r"[\w.:%-]{1,253}", host) else ""


def redact_diagnostic(value, secrets=(), *, tail=False):
    text = str(value)
    variants = {variant for secret in secrets if secret for variant in
                (secret, quote(secret, safe=""), quote_plus(secret), repr(secret)[1:-1])}
    if variants:
        pattern = "|".join(map(re.escape, sorted(variants, key=len, reverse=True)))
        text = re.sub(pattern, "[已隐藏]", text)
    # Keep only the host of any URL, including signed URLs and proxy routes.
    text = re.sub(r"(?i)(?:https?|socks5h?)://[^\s<>\"']+",
                  lambda m: diagnostic_host(m[0]) or "[已隐藏链接]", text)
    text = re.sub(r"""(?im)\b(?:set-cookie|cookie|(?:proxy-)?authorization)['"]?\s*[:=][^\r\n]*""",
                  "[已隐藏凭证]", text)
    text = re.sub(r"""(?i)\b(?:bearer|basic)\s+[a-z0-9._~+/=-]+""", "[已隐藏凭证]", text)
    text = re.sub(r"""(?i)\b[\w.-]*(?:token|secret|password|passwd|session(?:id)?|csrf|api[-_]?key|signature|auth|pwd|credential)[\w.-]*['"]?\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s,;&}\]]+)""",
                  "[已隐藏凭证]", text)
    text = re.sub(r"\?[^\s<>\"']+", "?[已隐藏参数]", text)
    text = " ".join(text.split())
    return text[-800:] if tail else text[:800]


def diagnostic_details(exc, stage, context):
    secrets = context.get("secrets", ())
    details = exc.details if isinstance(exc, MediaError) else {}
    raw = details.get("raw", exc)
    return {
        "stage": redact_diagnostic(stage, secrets),
        "rawType": redact_diagnostic(details.get("raw_type", type(raw).__name__), secrets),
        "rawSummary": redact_diagnostic(raw, secrets),
        "host": redact_diagnostic(context.get("host", ""), secrets),
        "proxyMode": redact_diagnostic(context.get("proxyMode", ""), secrets),
        "hasCookies": bool(context.get("hasCookies", False)),
        "trace": [redact_diagnostic(line, secrets) for line in context.get("trace", ())][-37:],
    }


def describe(exc, stage, debug=None):
    if isinstance(exc, MediaError):
        code = exc.code
        details = {key: exc.details[key] for key in ("line", "retryAfter") if key in exc.details}
    else:
        details = {}
        status = getattr(exc, "status", None) or getattr(exc, "code", None)
        reason = getattr(exc, "reason", exc)
        code = {401:"LOGIN", 402:"PAYWALL", 403:"FORBIDDEN", 404:"UNAVAILABLE",
                407:"PROXY_AUTH", 410:"UNAVAILABLE", 416:"SOURCE_CHANGED",
                429:"RATE_LIMIT", 451:"REGION"}.get(status)
        if status == 429 and getattr(exc, "headers", None):
            value = exc.headers.get("Retry-After")
            if value and re.fullmatch(r"\d+|[A-Za-z]{3}, \d{2} [A-Za-z]{3} \d{4} \d{2}:\d{2}:\d{2} GMT", value):
                details["retryAfter"] = value
        if not code and isinstance(status, int) and status >= 500:
            code = "SERVER"
        if not code:
            if isinstance(reason, ssl.SSLError):
                code = "TLS"
            elif isinstance(reason, (socket.gaierror, TimeoutError, ConnectionError, URLError)):
                code = "NETWORK"
            elif getattr(reason, "winerror", None) in (32, 33):
                code = "BUSY"
            elif getattr(reason, "errno", None) == errno.ENOSPC:
                code = "DISK_FULL"
            elif isinstance(reason, PermissionError):
                code = "PERMISSION"
            elif isinstance(reason, FileNotFoundError):
                code = "MISSING_FILE"
            else:
                message = str(exc).lower()
                groups = {"DRM":["drm","encrypted"],"PAYWALL":["paywall","premium","members-only"],
                          "CHALLENGE":["captcha","not a bot","robot","challenge"],
                          "REGION":["geo-restricted","not available in your country"],
                          "COOKIE_EXPIRED":["cookies have expired"],
                          "LOGIN":["login","sign in","age-restricted","nsfw","sensitive",
                                   "authentication","use --cookies"],
                          "UNAVAILABLE":["private video","removed","http error 404"],
                          "FORBIDDEN":["http error 403"],"RATE_LIMIT":["http error 429"],
                          "ENGINE":["unknown encoder","encoder not found"],"HDR":["no such filter: 'zscale","no such filter: 'tonemap"],
                          "CONTAINER":["not supported in container","could not find tag"],
                          "UNSUPPORTED":["unsupported url"],"DAMAGED":["invalid data","moov atom not found"],
                          "NO_MEDIA":["no video could be found"]}
                code = next((k for k, terms in groups.items() if any(t in message for t in terms)),
                            {"download":"NETWORK","probe":"DAMAGED","extract":"NO_MEDIA",
                             "connection":"NETWORK","ipc":"PARAMETER"}.get(stage,"CONVERT"))
    row = {"code":code, **ERRORS[code], "stage":stage, **details}
    if "line" in row:
        row["message"] += f"请检查第 {row['line']} 行。"
    captured = getattr(exc, "debug", None)
    if captured is not None:
        row["debug"] = {**captured}
    elif debug is not None or isinstance(exc, MediaError) and "raw" in exc.details:
        row["debug"] = diagnostic_details(exc, stage, debug or {})
    return row

