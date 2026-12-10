"""Bounded torrent input parsing and fail-closed network policy."""
import base64
import hashlib
import ipaddress
import os
import re
import socket
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, wait
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit
from urllib.request import getproxies, getproxies_environment

from shared.engine.errors import MediaError, diagnostic_host
from shared.engine.transport import Transport, proxy_url

from .publish import RESERVED, clean_name

MAX_METADATA = 8 * 1024**2
MAX_FILES = 10_000
MAX_PIECES = 1_000_000
MAX_SIZE = 2**63 - 1
MAX_TRACKERS = 128
PROBE_TIMEOUT = 2.5
DIAGNOSIS_TIMEOUT = 4.8
NETWORK_PROBES = ThreadPoolExecutor(max_workers=22, thread_name_prefix="torrent-network-check")
PROXY_ROUTE_KEYS = {"http", "https", "all", "socks", "socks5"}
SYSTEM_AUTO_PROXY = "系统使用自动代理，磁力无法套用；请关闭磁力代理或填写手动代理"
SYSTEM_INVALID_PROXY = "系统代理配置不统一或不完整；请关闭磁力代理或填写单一手动代理"
MANUAL_INVALID_PROXY = "手动代理地址为空或无效；请检查地址或关闭磁力代理"
TRACKER_SOURCE = "https://raw.githubusercontent.com/ngosang/trackerslist/master/trackers_best.txt"
PUBLIC_TRACKERS = (
    "https://tracker.aburaya.live/announce",
    "https://track3r.site/announce",
    "https://t1.hloli.org/announce",
    "https://tracker.nekomi.cn/announce",
    "https://004430.xyz/announce",
    "https://tr.nyacat.pw/announce",
    "https://tracker.pmman.tech/announce",
    "https://ht.therarbg.to/announce",
    "https://tracker.7471.top/announce",
    "https://tracker.foreverpirates.co/announce",
    "https://open.ftorrent.com/announce",
    "https://tracker.gcrenwp.top/announce",
    "https://t.213891.xyz/announce",
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://open.demonii.com:1337/announce",
    "udp://open.tracker.cl:1337/announce",
    "udp://exodus.desync.com:6969/announce",
    "udp://tracker-udp.gbitt.info:80/announce",
    "udp://tracker.startwork.cv:1337/announce",
    "http://tracker.opentrackr.org:1337/announce",
)
HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.I)
CONTROL = {"Cc", "Cf", "Cs"}


def has_control(text):
    return any(unicodedata.category(char) in CONTROL for char in text)


def public_ip(value, *, loopback=False):
    address = ipaddress.ip_address(value)
    address = getattr(address, "ipv4_mapped", None) or address
    return (loopback and address.is_loopback or
            address.is_global and not (address.is_multicast or address.is_reserved or
                                       getattr(address, "is_site_local", False)))


def public_host(host):
    if not host or "%" in host:
        return False
    try:
        return public_ip(host)
    except ValueError:
        try:
            socket.inet_aton(host)
        except OSError:
            pass
        else:
            return False
        try:
            labels = host.rstrip(".").encode("idna").decode("ascii").lower().split(".")
        except UnicodeError:
            return False
        return (len(host) <= 253 and len(labels) >= 2 and not labels[-1].isdigit()
                and labels[-1] not in {"local", "localhost", "localdomain", "internal", "home",
                                      "lan", "test", "invalid", "onion", "i2p", "arpa"}
                and all(HOST_LABEL.fullmatch(label) for label in labels))


def filter_trackers(values, *, udp=True, limit=MAX_TRACKERS):
    result = {}
    for value in values:
        if (not isinstance(value, str) or not 1 <= len(value) <= 2048 or has_control(value)
                or "\\" in value or any(char.isspace() for char in value)
                or re.search(r"%(?:0[0-9a-f]|1[0-9a-f]|7f)", value, re.I)):
            continue
        try:
            u = urlsplit(value)
            protocols = {"http", "https", "udp"} if udp else {"http", "https"}
            if (u.scheme not in protocols or not public_host(u.hostname) or "@" in u.netloc
                    or "#" in value or u.netloc.endswith(":") or u.port == 0
                    or u.scheme == "udp" and not u.port):
                continue
            host = u.hostname.encode("idna").decode("ascii")
            authority = f"[{host}]" if ":" in host else host
            if u.port is not None and (u.scheme, u.port) not in {("http", 80), ("https", 443)}:
                authority += f":{u.port}"
            url = u._replace(netloc=authority, path=u.path or "/").geturl()
            result[url] = None
        except (UnicodeError, ValueError):
            continue
        if len(result) >= limit:
            break
    return list(result)


def tracker_display(url):
    """Safe for diagnostics even when the passkey is a path segment."""
    return diagnostic_host(url) or "[tracker]"


def parse_magnet(uri):
    if (not isinstance(uri, str) or has_control(uri) or len(uri.encode("utf-8")) > 8192
            or not uri.startswith("magnet:?") or "#" in uri
            or re.search(r"%(?![0-9a-fA-F]{2})", uri)):
        raise ValueError("磁力链接格式无效或超过 8192 字节")
    params = parse_qsl(uri[8:], errors="strict", max_num_fields=1024)
    if any(has_control(key) or has_control(value) for key, value in params):
        raise ValueError("磁力链接含控制字符")
    v1 = set()
    v2 = set()
    for key, value in params:
        if key != "xt":
            continue
        if re.fullmatch(r"urn:btih:[a-f0-9]{40}", value, re.I):
            v1.add(value[9:].lower())
        elif re.fullmatch(r"urn:btih:[a-z2-7]{32}", value, re.I):
            v1.add(base64.b32decode(value[9:], casefold=True).hex())
        elif re.fullmatch(r"urn:btmh:1220[a-f0-9]{64}", value, re.I):
            v2.add(value[13:].lower())
    if not (v1 or v2) or len(v1) > 1 or len(v2) > 1:
        raise ValueError("磁力链接缺少有效哈希或包含相互冲突的哈希")
    v1, v2 = next(iter(v1), None), next(iter(v2), None)
    title = clean_name(next((value for key, value in params if key == "dn"), v1 or v2))[:160]
    trackers = filter_trackers(value for key, value in params if key == "tr")
    trusted = [("xt", "urn:btih:" + v1)] if v1 else []
    if v2:
        trusted.append(("xt", "urn:btmh:1220" + v2))
    trusted += [("tr", url) for url in trackers]
    canonical = "magnet:?" + urlencode(trusted)
    if len(canonical) > 8192:
        # The percent-encoded trusted representation may grow relative to the input.
        while trackers and len(canonical) > 8192:
            trackers.pop()
            trusted.pop()
            canonical = "magnet:?" + urlencode(trusted)
    return {"uri": canonical, "title": title, "infohashV1": v1, "infohashV2": v2,
            "trackers": trackers}


class Bencode:
    def __init__(self, raw):
        if type(raw) is not bytes or not 0 < len(raw) <= MAX_METADATA:
            raise ValueError("种子大小超出 8 MiB 限制")
        self.raw, self.pos, self.items, self.info = raw, 0, 0, None

    def decode(self, depth=0):
        self.items += 1
        if depth > 32 or self.items > 200_000 or self.pos >= len(self.raw):
            raise ValueError("种子结构超过限制或数据不完整")
        marker = self.raw[self.pos:self.pos + 1]
        if marker in (b"l", b"d"):
            self.pos += 1
            value = [] if marker == b"l" else {}
            while self.raw[self.pos:self.pos + 1] != b"e":
                item = self.decode(depth + 1)
                if marker == b"l":
                    value.append(item)
                    continue
                if type(item) is not bytes or item in value:
                    raise ValueError("种子包含非法或重复字典键")
                start = self.pos
                value[item] = self.decode(depth + 1)
                if depth == 0 and item == b"info":
                    self.info = self.raw[start:self.pos]
            self.pos += 1
            return value
        integer = marker == b"i"
        start = self.pos + integer
        end = self.raw.find(b"e" if integer else b":", start, start + (21 if integer else 9))
        token = self.raw[start:end] if end >= 0 else b""
        if not re.fullmatch(rb"(?:0|-?[1-9][0-9]*)" if integer else rb"(?:0|[1-9][0-9]*)", token):
            raise ValueError("种子 bencode 格式无效")
        number = int(token)
        self.pos = end + 1
        if integer:
            return number
        start, self.pos = self.pos, self.pos + number
        if self.pos > len(self.raw):
            raise ValueError("种子字节串不完整")
        return self.raw[start:self.pos]


def _text(value):
    if type(value) is not bytes:
        raise ValueError("种子文本字段无效")
    return value.decode("utf-8", errors="strict")


def _segment(text):
    if not isinstance(text, str) or has_control(text):
        raise ValueError("种子路径包含非法字符")
    normalized = unicodedata.normalize("NFC", text)
    if (normalized in ("", ".", "..") or normalized.endswith((".", " "))
            or any(char in '<>:"/\\|?*' for char in normalized)
            or len(normalized.encode("utf-16-le")) > 510
            or normalized.split(".")[0].rstrip().casefold() == "clock$"
            or RESERVED.fullmatch(normalized.split(".")[0].rstrip())):
        raise ValueError("种子包含不安全的 Windows 路径")
    return normalized.casefold()


def validate_manifest(files, *, piece_count=0):
    if not 1 <= len(files) <= MAX_FILES or type(piece_count) is not int or not 0 <= piece_count <= MAX_PIECES:
        raise ValueError("种子文件数或分片数超过限制")
    seen, parents, total = set(), set(), 0
    result = []
    for index, entry in enumerate(files):
        path, size = entry["path"], entry["size"]
        if not isinstance(path, str) or len(path) > 4096:
            raise ValueError("种子路径无效或过长")
        parts = path.split("/")
        if len(parts) > 33 or type(size) is not int or not 0 <= size <= MAX_SIZE - total:
            raise ValueError("种子目录深度或长度超过限制")
        normalized = tuple(_segment(part) for part in parts)
        prefixes = {normalized[:n] for n in range(1, len(normalized))}
        if normalized in seen or normalized in parents or prefixes & seen:
            raise ValueError("种子存在重名或文件与目录路径冲突")
        seen.add(normalized)
        parents.update(prefixes)
        # A normalized directory may have different original spellings on disk.
        # Each full file path retains its exact spelling for libtorrent and publication.
        total += size
        result.append({"index": index, "path": path, "size": size,
                       "normKey": "/".join(normalized), "pad": bool(entry.get("pad"))})
    return result


def _length(entry):
    if not isinstance(entry, dict) or not isinstance(entry.get(b"attr", b""), bytes):
        raise ValueError("种子文件属性无效")
    attr = entry.get(b"attr", b"")
    if b"l" in attr or b"symlink path" in entry:
        raise ValueError("种子不能包含符号链接")
    size = entry.get(b"length")
    if type(size) is not int or not 0 <= size <= MAX_SIZE:
        raise ValueError("种子文件长度无效")
    return size, b"p" in attr


def _v1_files(info, name):
    if b"files" not in info:
        size, pad = _length(info)
        return [{"path": name, "size": size, "pad": pad}]
    entries = info[b"files"]
    if b"length" in info or not isinstance(entries, list) or not 1 <= len(entries) <= MAX_FILES:
        raise ValueError("多文件种子清单无效或超过限制")
    files, fallback = [], []
    for entry in entries:
        size, pad = _length(entry)
        for key in (b"path", b"path.utf-8"):
            if key == b"path.utf-8" and key not in entry:
                continue
            path = entry.get(key)
            if not isinstance(path, list) or not 1 <= len(path) <= 32:
                raise ValueError("种子文件路径无效")
            parts = [_text(part) for part in path]
            for part in parts:
                _segment(part)
            if key == b"path":
                fallback.append({"path": name + "/" + "/".join(parts), "size": size, "pad": pad})
        files.append({"path": name + "/" + "/".join(parts), "size": size, "pad": pad})
    validate_manifest(fallback)
    return files


def _v2_files(tree, name, piece_length, *, hybrid_multi):
    files = []
    pieces = 0

    def walk(node, parts):
        nonlocal pieces
        if not isinstance(node, dict) or not node or len(parts) > 32:
            raise ValueError("v2 种子文件树无效")
        if b"" in node:
            if not parts or len(node) != 1 or len(files) >= MAX_FILES:
                raise ValueError("v2 种子文件树存在冲突或文件数超限")
            size, pad = _length(node[b""])
            root = node[b""].get(b"pieces root")
            if size and (type(root) is not bytes or len(root) != 32):
                raise ValueError("v2 文件缺少有效的分片树根")
            pieces += (size + piece_length - 1) // piece_length
            files.append({"path": "/".join((name, *parts)), "size": size, "pad": pad})
            return
        for key, value in node.items():
            part = _text(key)
            _segment(part)
            walk(value, (*parts, part))

    walk(tree, ())
    single = not hybrid_multi and len(tree) == 1 and len(files) == 1 and files[0]["path"].count("/") == 1
    if single:
        files[0]["path"] = files[0]["path"].split("/", 1)[1]
    return files, pieces, not single


def parse_torrent_bytes(raw):
    decoder = Bencode(raw)
    top = decoder.decode()
    if decoder.pos != len(raw) or not isinstance(top, dict) or not isinstance(top.get(b"info"), dict):
        raise ValueError("种子缺少有效的 info 字典")
    info, info_bytes = top[b"info"], decoder.info
    name = _text(info.get(b"name"))
    _segment(name)
    name = _text(info.get(b"name.utf-8", info[b"name"]))
    _segment(name)
    length = info.get(b"piece length")
    if type(length) is not int or not 1 <= length <= 2**31 - 1:
        raise ValueError("分片长度无效")
    v2 = info.get(b"meta version") == 2
    if b"meta version" in info and not v2:
        raise ValueError("不支持的种子版本")
    v1 = b"pieces" in info or not v2
    files = None
    if v1:
        pieces = info.get(b"pieces")
        if not isinstance(pieces, bytes) or len(pieces) % 20:
            raise ValueError("v1 分片哈希清单无效")
        files = validate_manifest(_v1_files(info, name), piece_count=len(pieces) // 20)
        total = sum(item["size"] for item in files)
        if len(pieces) // 20 != (total + length - 1) // length:
            raise ValueError("v1 分片数与文件长度不一致")
    multi = b"files" in info
    if v2:
        if length < 16384 or length & (length - 1):
            raise ValueError("v2 分片长度无效")
        tree, count, multi = _v2_files(info.get(b"file tree"), name, length, hybrid_multi=multi)
        tree = validate_manifest(tree, piece_count=count)
        if files is None:
            files = tree
        elif {(x["path"], x["size"]) for x in files if not x["pad"]} != {
                (x["path"], x["size"]) for x in tree if not x["pad"]}:
            raise ValueError("混合种子的 v1 与 v2 清单不一致")
    announce = [top.get(b"announce")]
    if isinstance(top.get(b"announce-list"), list):
        for tier in top[b"announce-list"]:
            if isinstance(tier, list):
                announce.extend(tier)
    trackers = filter_trackers(value.decode("utf-8", "replace") for value in announce if isinstance(value, bytes))
    # Preserve the hash-critical original info dictionary. Only approved top-level
    # fields are passed to the native loader, so WebSeeds and DHT nodes stay out.
    safe = b"d4:info" + info_bytes
    if v2 and isinstance(top.get(b"piece layers"), dict):
        layers = top[b"piece layers"]
        if any(len(key) != 32 or type(value) is not bytes or len(value) % 32 for key, value in layers.items()):
            raise ValueError("v2 分片层损坏")
        safe += b"12:piece layersd" + b"".join(_bstr(k) + _bstr(v) for k, v in sorted(layers.items())) + b"e"
    return {"infohashV1": hashlib.sha1(info_bytes, usedforsecurity=False).hexdigest() if v1 else None,
            "infohashV2": hashlib.sha256(info_bytes).hexdigest() if v2 else None,
            "title": name, "isPrivate": info.get(b"private") == 1, "isMultiFile": multi, "pieceLength": length,
            "files": files, "trackers": trackers, "torrentBytes": safe + b"e"}


def _bstr(value):
    return str(len(value)).encode("ascii") + b":" + value


def refresh_public_trackers(proxy_fn, *, url=None):
    try:
        source = url or TRACKER_SOURCE
        if not filter_trackers([source], udp=False) or urlsplit(source).scheme != "https":
            raise ValueError
        proxy = proxy_fn()
        transport = Transport(proxy["mode"], proxy.get("url"), timeout=10)
        with transport.bounded_metadata(512 * 1024 + 1, 15), transport.open(source) as response:
            data = response.read(512 * 1024 + 1)
        if len(data) > 512 * 1024:
            raise ValueError
        result = filter_trackers(data.decode("utf-8").splitlines())
        if not result:
            raise ValueError
        return result
    except Exception:
        raise MediaError("NETWORK", raw="公网 Tracker 列表刷新失败或超出 512 KiB") from None


def parse_proxy(address):
    if not isinstance(address, str) or not 1 <= len(address) <= 1024:
        raise ValueError("Invalid torrent proxy")
    try:
        url = proxy_url(address)
        proxy = urlsplit(url)
        if (proxy.username == "" or has_control(unquote(proxy.username or ""))
                or has_control(unquote(proxy.password or ""))):
            raise ValueError
        if proxy.scheme.startswith("socks") and any(len(unquote(value or "").encode()) > 255
                                                    for value in (proxy.username, proxy.password)):
            raise ValueError
        return url
    except (MediaError, ValueError):
        raise ValueError("Invalid torrent proxy") from None


def _complete_proxy_routes(routes):
    return bool(routes.get("all") or routes.get("socks") or routes.get("socks5")
                or routes.get("http") and routes.get("https"))


def _system_proxy():
    routes = getproxies()
    if os.name == "nt":
        from .platform_win.proxy import registry
        current = registry()
        env = getproxies_environment()
        if (current.get("AutoConfigURL") or current.get("AutoDetect")) and not _complete_proxy_routes(env):
            raise MediaError("PROXY", raw=SYSTEM_AUTO_PROXY)
        if current.get("ProxyEnable") and not any(routes.get(key) for key in PROXY_ROUTE_KEYS):
            # urllib lets even a bypass-only environment mask the Windows static routes.
            from urllib.request import getproxies_registry
            routes = getproxies_registry()
    try:
        choices = {proxy_url(value) for key, value in routes.items() if key in PROXY_ROUTE_KEYS and value}
        if not choices:
            return None
        if len(choices) != 1 or not _complete_proxy_routes(routes):
            raise ValueError
        return parse_proxy(choices.pop())
    except (MediaError, ValueError):
        raise MediaError("PROXY", raw=SYSTEM_INVALID_PROXY) from None


def build_network_policy(proxy, settings):
    mode = proxy.get("mode")
    address = None
    if settings["torrentUseProxy"] and mode != "direct":
        if mode == "system":
            address = _system_proxy()
        else:
            try:
                if mode != "manual":
                    raise ValueError
                address = parse_proxy(proxy.get("url"))
            except ValueError:
                raise MediaError("PROXY", raw=MANUAL_INVALID_PROXY) from None
    return {"networkEnabled": True, "enableDht": address is None, "proxy": address,
            "port": settings["torrentPort"], "uploadLimitKbps": settings["torrentUploadLimitKbps"],
            "downloadLimitKbps": settings["torrentDownloadLimitKbps"]}


def _probe_remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def _probe_proxy(address, deadline):
    proxy = urlsplit(address)
    with socket.create_connection((proxy.hostname, proxy.port), timeout=min(2, _probe_remaining(deadline))):
        return True


def _probe_tracker(url, address, deadline):
    route = urlsplit(url)
    params = {"info_hash": bytes(20), "peer_id": "-SY0000-000000000000", "port": 6881,
              "uploaded": 0, "downloaded": 0, "left": 1, "compact": 1, "numwant": 1, "event": "stopped"}
    query = [part for part in route.query.split("&") if part and unquote(part.partition("=")[0]) not in params]
    query.append(urlencode(params, quote_via=quote))
    route = route._replace(query="&".join(query))
    # The selected proxy resolves public host names itself, as it does for normal desktop requests.
    transport = Transport("manual" if address else "direct", address, timeout=PROBE_TIMEOUT, remote=not address)
    # Use the shared connector for a single request. Do not follow redirects or read error bodies.
    conn, _, _ = transport._connect(route.geturl(), _probe_remaining(deadline))
    try:
        conn.sock.settimeout(_probe_remaining(deadline))
        conn.request("GET", route.path + "?" + route.query, headers={"Host": route.netloc})
        with conn.getresponse() as response:
            if conn.sock is not None:
                conn.sock.settimeout(_probe_remaining(deadline))
            return response.status == 200 and response.read(1) == b"d"
    finally:
        conn.close()


def _probe_dht(entry, deadline):
    host, _, port = entry.rpartition(":")
    _probe_remaining(deadline)
    targets = socket.getaddrinfo(host, int(port), type=socket.SOCK_DGRAM)
    for family, kind, protocol, _, target in targets:
        if public_ip(target[0]):
            break
    else:
        return False
    token, node = os.urandom(4), os.urandom(20)
    packet = b"d1:ad2:id" + _bstr(node) + b"e1:q4:ping1:t" + _bstr(token) + b"1:y1:qe"
    with socket.socket(family, kind, protocol) as sock:
        sock.settimeout(_probe_remaining(deadline))
        sock.connect(target)
        sock.send(packet)
        sock.settimeout(_probe_remaining(deadline))
        decoder = Bencode(sock.recv(4096))
    reply = decoder.decode()
    if decoder.pos != len(decoder.raw) or not isinstance(reply, dict):
        return False
    response = reply.get(b"r")
    node_id = response.get(b"id") if isinstance(response, dict) else None
    return (reply.get(b"t") == token and reply.get(b"y") == b"r"
            and isinstance(node_id, bytes) and len(node_id) == 20)


def _network_check_result(level, summary, items):
    return {"level": level, "summary": summary, "checkedAt": time.time(), "items": [
        {"key": key, "label": label, "status": status, "detail": detail}
        for (key, label), (status, detail) in zip(
            (("mode", "联网模式"), ("interface", "出口网卡"),
             ("trackers", "公开加速节点"), ("dht", "全网自动寻源")), items)
    ]}


def diagnose_torrent_network(proxy_fn, settings):
    """Probe only the saved network route, without calling into a running torrent session."""
    from .torrent_worker import DHT_BOOTSTRAP_NODES, detect_outbound_ips

    started = time.monotonic()
    policy_future = NETWORK_PROBES.submit(lambda: build_network_policy(proxy_fn(), settings))
    try:
        policy = policy_future.result(timeout=max(0, started + PROBE_TIMEOUT - time.monotonic()))
    except Exception as exc:
        policy_future.cancel()
        detail = exc.details.get("raw") if isinstance(exc, MediaError) else None
        if detail not in (SYSTEM_AUTO_PROXY, SYSTEM_INVALID_PROXY, MANUAL_INVALID_PROXY):
            detail = "暂时无法读取磁力联网设置，请重试。"
        unavailable = ("info", "代理未就绪，暂无法检测" if isinstance(exc, MediaError) and exc.code == "PROXY"
                       else "联网模式未就绪，暂无法检测")
        return _network_check_result("error", detail, (("error", detail), unavailable, unavailable, unavailable))

    address = policy["proxy"]
    trackers = filter_trackers(settings.get("torrentTrackers") or PUBLIC_TRACKERS, udp=False, limit=16)
    nodes = DHT_BOOTSTRAP_NODES.split(",") if not address else []
    deadline = min(started + DIAGNOSIS_TIMEOUT, time.monotonic() + PROBE_TIMEOUT)
    route_future = (NETWORK_PROBES.submit(_probe_proxy, address, deadline) if address
                    else NETWORK_PROBES.submit(detect_outbound_ips))
    tracker_futures = [NETWORK_PROBES.submit(_probe_tracker, url, address, deadline) for url in trackers]
    dht_futures = [NETWORK_PROBES.submit(_probe_dht, node, deadline) for node in nodes]
    done, pending = wait([route_future, *tracker_futures, *dht_futures], timeout=max(0, deadline - time.monotonic()))
    # A slow system name lookup must never hold up the command reply.
    for future in pending:
        future.cancel()

    def responded(future):
        try:
            return future in done and bool(future.result())
        except Exception:
            return False

    route_ok = responded(route_future)
    tracker_count = sum(map(responded, tracker_futures))
    dht_count = sum(map(responded, dht_futures))
    if address:
        mode = (("ok", "代理模式 · 代理端口可连通") if route_ok else
                ("error", "代理模式 · 无法连接到代理端口，请检查代理软件是否已启动"))
        interface = ("info", "代理模式下由代理转发，无需锁定本地网卡")
        dht = ("info", "代理模式下为防止隐私泄露已自动关闭全网寻源，将通过代理连接加速节点")
    else:
        mode = ("ok", "直连模式 · 走本地宽带，不消耗代理流量")
        interface = (("ok", "已自动锁定系统默认上网网卡") if route_ok else
                     ("warn", "未识别到默认出口网卡，将使用系统自动选择"))
        dht = (("ok", f"已连通（{dht_count} / {len(nodes)} 个引导入口响应）") if dht_count else
               ("warn", f"全网寻源入口未回应（0 / {len(nodes)}），可能受当前网络限制，将主要依靠公开加速节点找资源"))

    count_text = f"{tracker_count} / {len(trackers)} 个公开加速节点"
    if not trackers:
        tracker_item = ("warn", "当前列表没有可体检的公开加速节点，建议更新加速节点")
    elif tracker_count >= 3:
        tracker_item = ("ok", f"{count_text}可正常连通")
    elif tracker_count:
        tracker_item = ("warn", f"仅 {count_text}连通，建议尝试更新加速节点")
    else:
        tracker_item = ("error", f"{count_text}连通，建议检查网络、更新加速节点或调整代理设置")
    items = (mode, interface, tracker_item, dht)
    if address and not route_ok:
        level, summary = "error", "请确认代理软件已启动，或关闭磁力代理后重新体检。"
    elif not trackers:
        level, summary = "warn", "当前列表没有可体检的公开加速节点，建议更新加速节点后重试。"
    elif not tracker_count:
        level = "error"
        summary = ("公开加速节点均未回应，可更新节点或检查代理；全网自动寻源已连通，仍可尝试下载。"
                   if dht_count else "目前找不到可用的公开寻源入口，请更新加速节点或检查联网设置后重试。")
    elif not address and not dht_count:
        level = "warn"
        summary = f"全网寻源入口未回应，还有 {tracker_count} 个公开加速节点可用。热门资源可先直连，海外冷门资源可尝试开启代理。"
    elif tracker_count < 3:
        level, summary = "warn", "目前只有少量公开加速节点可用，建议更新加速节点后重新体检。"
    elif interface[0] == "warn":
        level, summary = "warn", "公开加速节点与全网自动寻源可用，下载时会由系统自动选择上网网卡。"
    else:
        level = "ok"
        summary = ("代理与公开加速节点均可连通，可使用当前设置下载。" if address
                   else "公开加速节点与全网自动寻源均可连通，可使用直连下载。")
    return _network_check_result(level, summary, items)
