import io
import ipaddress
import re
import socket
import struct
import xml.etree.ElementTree as ET
from http.cookiejar import Cookie, CookieJar, DefaultCookiePolicy
from urllib.parse import urlsplit

from .errors import MediaError

X_HOSTS = {prefix + host for prefix in ("", "www.", "mobile.") for host in ("twitter.com", "x.com")}
FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")


def parts(url):
    try:
        u = urlsplit(url)
        if (u.scheme not in ("http", "https") or not u.hostname or u.username is not None
                or u.password is not None or u.port == 0 or "\\" in url
                or any(ord(c) <= 32 or ord(c) == 127 for c in url)):
            raise ValueError
        return u
    except (TypeError, ValueError):
        raise MediaError("INVALID_URL") from None


def normalize(url):
    u = parts(url)
    if u.hostname.lower() in X_HOSTS:
        match = re.fullmatch(r"/(?:[^/]+|i/web)/status/([0-9]+)(?:/video/([1-9]\d*))?/?", u.path)
        if match:
            return "https://x.com/i/web/status/" + match[1], int(match[2]) if match[2] else None
    return url, None


def links(text):
    found = {}
    for token in re.findall(r'https?://[^\s<>"，。]+', text):
        url, index = normalize(token.rstrip(").,]"))
        found.setdefault(url, index)
    return list(found.items())


def addresses(url, allow_loopback=False, *, allow_fake_ip=True):
    u = parts(url)
    records = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80),
                                 type=socket.SOCK_STREAM)
    result = []
    for record in records:
        address = ipaddress.ip_address(record[4][0].split("%")[0])
        address = getattr(address, "ipv4_mapped", None) or address
        if address in FAKE_IP_NET:
            if not allow_fake_ip:
                raise MediaError("DESTINATION")
            result.append(str(address))
            continue
        if allow_loopback and address.is_loopback:
            result.append(str(address))
            continue
        if not address.is_global or address.is_multicast or getattr(address, "is_site_local", False):
            raise MediaError("DESTINATION")
        result.append(str(address))
    if not result:
        raise MediaError("NETWORK")
    return result


def check_metadata(info):
    if info.get("has_drm") or info.get("is_drm"):
        raise MediaError("DRM")


def check_hls(text):
    if not text.lstrip("\ufeff").startswith("#EXTM3U"):
        raise MediaError("DAMAGED")
    for line in text.splitlines():
        line = line.strip()
        if line.split(":", 1)[0].upper() in ("#EXT-X-KEY","#EXT-X-SESSION-KEY"):
            attrs = line.partition(":")[2]
            methods = re.findall(r'(?:^|,)\s*METHOD\s*=\s*([^,]+)', attrs, re.I)
            if methods != ["NONE"]:
                raise MediaError("DRM")


def check_dash(data):
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        raise MediaError("DAMAGED") from None
    if any(e.tag.split("}")[-1] == "ContentProtection" for e in root.iter()):
        raise MediaError("DRM")


def check_mp4(stream):
    """Walk ISO BMFF headers without searching compressed samples or loading mdat."""
    if isinstance(stream, bytes):
        stream = io.BytesIO(stream)
    stream.seek(0, 2)
    end = stream.tell()
    def walk(pos, limit, depth):
        if depth > 24:
            raise MediaError("DAMAGED")
        while pos + 8 <= limit:
            stream.seek(pos)
            size, tag = struct.unpack(">I4s", stream.read(8))
            header = 8
            if tag in (b"encv", b"enca", b"sinf", b"pssh"):
                raise MediaError("DRM")
            if size == 1:
                ext = stream.read(8)
                if len(ext) != 8:
                    break
                size, header = int.from_bytes(ext), 16
            if not size:
                size = limit - pos
            if size < header:
                break
            inside = {b"moov":0,b"trak":0,b"mdia":0,b"minf":0,b"stbl":0,
                      b"moof":0,b"traf":0,b"stsd":8,b"avc1":78,b"hvc1":78,b"mp4a":28}
            if tag in inside:
                walk(pos + header + inside[tag], min(pos+size, limit), depth+1)
            pos += size
    walk(0, end, 0)
    stream.seek(0)


def parse_cookies(text, sites):
    lines = text.lstrip("\ufeff").splitlines()
    if len(text.encode()) > 5*1024**2 or not lines or lines[0].strip() not in (
            "# Netscape HTTP Cookie File", "# HTTP Cookie File"):
        raise MediaError("COOKIE_FORMAT", line=1)
    jar = CookieJar(DefaultCookiePolicy(strict_ns_domain=DefaultCookiePolicy.DomainStrictNonDomain))
    selected = {s.lower().strip(".") for s in sites}
    if selected & X_HOSTS:
        selected.update(("twitter.com","x.com"))
    for n, line in enumerate(lines[1:], 2):
        http_only = line.startswith("#HttpOnly_")
        if http_only:
            line = line[len("#HttpOnly_"):]
        elif not line.strip() or line.startswith("#"):
            continue
        try:
            raw, sub, path, secure, expiry, name, value = line.split("\t")
            domain = raw.removeprefix(".").lower()
            if (not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9-]+", domain)
                    or sub not in ("TRUE","FALSE") or secure not in ("TRUE","FALSE")
                    or raw.startswith(".") != (sub=="TRUE") or not path.startswith("/")
                    or not re.fullmatch(r"[!#$%&'*+.^_\x60|~0-9A-Za-z-]+", name)
                    or re.search(r"[\x00-\x1f\x7f;]", path + value)
                    or (expiry and not re.fullmatch(r"[0-9]+", expiry))):
                raise ValueError
            expires = int(expiry or 0) or None
        except (ValueError, OverflowError):
            raise MediaError("COOKIE_FORMAT", line=n) from None
        if not any(domain == s or domain.endswith("." + s) for s in selected):
            continue
        cookie = Cookie(0,name,value,None,False,raw.lower(),sub=="TRUE",raw.startswith("."),
                        path,True,secure=="TRUE",expires,expires is None,None,None,
                        {"HttpOnly":None} if http_only else {})
        if not cookie.is_expired():
            jar.set_cookie(cookie)
    return jar

