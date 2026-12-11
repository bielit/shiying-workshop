"""Versioned JSON-lines control protocol for the isolated libtorrent session."""
import base64
import hashlib
import http.client
import ipaddress
import json
import os
import queue
import select
import socket
import socketserver
import ssl
import sys
import time
from pathlib import Path
from threading import BoundedSemaphore, Event, Lock, Thread
from urllib.parse import unquote, urlencode, urlsplit
from uuid import UUID, uuid4

from shared.engine.errors import MediaError
from shared.engine.transport import Transport, socks_connect, tls_context

from .config import TORRENT_DEFAULTS, torrent_settings
from .torrent_policy import (MAX_FILES, MAX_METADATA, MAX_PIECES, filter_trackers, parse_magnet, parse_proxy,
                             parse_torrent_bytes, public_host, public_ip, validate_manifest)
from .torrent_publish import checked_path
from .torrent_runtime import VERSION, load_libtorrent

PROTOCOL_VERSION = 1
MAX_REQUEST = MAX_REPLY = 100 * 1024**2
DHT_BOOTSTRAP_NODES = ("router.bittorrent.com:6881,router.utorrent.com:6881,dht.transmissionbt.com:6881,"
                       "dht.aelitis.com:6881,dht.libtorrent.org:25401")
LIMITS = {"uploadLimitKbps": "torrentUploadLimitKbps",
          "downloadLimitKbps": "torrentDownloadLimitKbps", "port": "torrentPort"}
OFFLINE_SETTINGS = {
    "listen_interfaces": "", "enable_dht": False, "enable_lsd": False,
    "enable_upnp": False, "enable_natpmp": False, "enable_ip_notifier": False,
    "enable_outgoing_tcp": False, "enable_incoming_tcp": False,
    "enable_outgoing_utp": False, "enable_incoming_utp": False,
    "ssrf_mitigation": True, "validate_https_trackers": True, "apply_ip_filter_to_trackers": True,
    "max_metadata_size": MAX_METADATA - 8, "prefer_udp_trackers": False, "stop_tracker_timeout": 0,
}
BLOCKED = (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
    "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24",
    "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24",
    "224.0.0.0/3", "::/3", "2001::/23", "2001:db8::/32", "2002::/16",
    "4000::/2", "8000::/1",
)


def detect_outbound_ips():
    """Ask the system which source addresses it would use, without sending packets."""
    ips = []
    for family, target in ((socket.AF_INET, ("8.8.8.8", 80)),
                           (socket.AF_INET6, ("2001:4860:4860::8888", 80))):
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as sock:
                sock.connect(target)
                host = sock.getsockname()[0].split("%", 1)[0]
            addr = ipaddress.ip_address(host)
            if not (addr.is_loopback or addr.is_link_local or addr.is_unspecified) and host not in ips:
                ips.append(host)
        except (OSError, ValueError):
            continue
    return ips


def _handshaked_peers(handle):
    try:
        return sum(bool(peer.client) and not (
            getattr(peer, "flags", 0) & (getattr(peer, "connecting", 0) |
                                         getattr(peer, "handshake", 0) | getattr(peer, "queued", 0))
        ) for peer in handle.get_peer_info())
    except Exception:
        return 0


def _working_trackers(handle):
    try:
        return sum(any(
            item.get("start_sent") and not item.get("fails") and not item.get("last_error", {}).get("value")
            for endpoint in tracker.get("endpoints", [tracker])
            for item in endpoint.get("info_hashes", [endpoint])
        ) for tracker in handle.trackers())
    except Exception:
        return 0


def _resume_endpoints(endpoints, *, loopback):
    allowed = []
    for host, port in endpoints:
        if type(port) is not int or not 1 <= port <= 65535:
            continue
        try:
            address = ipaddress.ip_address(host)
            address = getattr(address, "ipv4_mapped", None) or address
            if (address.is_loopback if loopback else public_ip(address)):
                allowed.append((host, port))
        except ValueError:
            continue
    return allowed


class WorkerError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def proxy_settings(value):
    # These are the supported settings_pack::proxy_type_t values.
    types = {"socks5": 2, "socks5h": 2, "http": 4}
    if value is None:
        return {"proxy_type": 0, "proxy_hostname": "", "proxy_port": 0,
                "proxy_username": "", "proxy_password": "", "force_proxy": False}
    if (not isinstance(value, str) or not 1 <= len(value) <= 1024
            or "\\" in value or any(char.isspace() or ord(char) < 32 for char in value)):
        raise ValueError("Invalid proxy")
    proxy = urlsplit(value)
    if (proxy.scheme not in types or not proxy.hostname or not proxy.port
            or proxy.path or proxy.query or proxy.fragment or proxy.username == ""
            or proxy.password is not None and proxy.username is None):
        raise ValueError("Invalid proxy")
    username, password = unquote(proxy.username or ""), unquote(proxy.password or "")
    if any(ord(char) < 32 or ord(char) == 127 for char in username + password):
        raise ValueError("Invalid proxy credentials")
    return {"proxy_type": types[proxy.scheme] + bool(username), "proxy_hostname": proxy.hostname,
            "proxy_port": proxy.port, "proxy_username": username, "proxy_password": password,
            "proxy_hostnames": True, "proxy_peer_connections": True, "proxy_tracker_connections": True,
            "force_proxy": True}


class TcpProxy(socketserver.ThreadingTCPServer):
    """Make only TCP CONNECT requests to the configured upstream proxy."""

    daemon_threads = True
    request_queue_size = 32

    def __init__(self, address):
        self.address = urlsplit(address)
        self.transport = Transport("manual", address, timeout=3)
        self.closing, self.healthy = Event(), Event()
        self.lock = Lock()
        self.sockets, self.answers, self.http_trackers = set(), {}, {}
        self.credentials = "shiying:" + uuid4().hex
        self.connections = BoundedSemaphore(64)
        super().__init__(("127.0.0.1", 0), ProxyHandler)
        Thread(target=self.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
        Thread(target=self._probe, daemon=True).start()

    @property
    def native_url(self):
        return f"http://{self.credentials}@127.0.0.1:{self.server_address[1]}"

    def tracker_url(self, url):
        route = urlsplit(url)
        if route.scheme != "http":
            return url
        # Native SSRF checks see this adapter's loopback address for plaintext
        # trackers. Keep an /announce alias and restore the exact upstream path.
        alias = "/announce" + hashlib.sha256((self.credentials + url).encode("utf-8")).hexdigest()
        with self.lock:
            self.http_trackers.pop((route.netloc, alias), None)
            self.http_trackers[(route.netloc, alias)] = route
            if len(self.http_trackers) > 4096:
                self.http_trackers.pop(next(iter(self.http_trackers)))
        return route._replace(path=alias, query="").geturl()

    def tracker_request(self, route):
        with self.lock:
            original = self.http_trackers.get((route.netloc, route.path))
        if original is None:
            return None
        query = "&".join(filter(None, (original.query, route.query)))
        return original._replace(query=query)

    def handle_error(self, request, client_address):
        pass

    def tunnel(self, host, port):
        proxy = self.address
        stream = socket.create_connection((proxy.hostname, proxy.port), timeout=3)
        try:
            if proxy.scheme == "https":
                stream = tls_context().wrap_socket(stream, server_hostname=proxy.hostname)
            if proxy.scheme.startswith("socks"):
                socks_connect(stream, proxy, host, port)
            else:
                authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
                headers = f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n"
                if proxy.username is not None:
                    user = unquote(proxy.username) + ":" + unquote(proxy.password or "")
                    token = base64.b64encode(user.encode()).decode("ascii")
                    headers += f"Proxy-Authorization: Basic {token}\r\n"
                stream.sendall((headers + "\r\n").encode("ascii"))
                with http.client.HTTPResponse(stream, method="HEAD") as reply:
                    reply.begin()
                    if reply.status != 200:
                        raise OSError("BT proxy CONNECT failed")
            return stream
        except BaseException:
            stream.close()
            raise

    def _probe(self):
        while not self.closing.is_set():
            try:
                with self.tunnel("1.1.1.1", 443):
                    self.healthy.set()
            except (OSError, MediaError, http.client.HTTPException):
                self.healthy.clear()
                self._interrupt()
            self.closing.wait(2)

    def _interrupt(self):
        with self.lock:
            for stream in self.sockets:
                try:
                    stream.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def resolve(self, host):
        try:
            return host if public_ip(host) else None
        except ValueError:
            if not public_host(host):
                return None
        with self.lock:
            expiry, result = self.answers.get(host, (0, None))
        if time.monotonic() < expiry:
            return result
        # Resolve via the upstream tunnel and pin the public result for CONNECT.
        result = None
        for kind in (1, 28):
            url = "https://1.1.1.1/dns-query?" + urlencode({"name": host, "type": kind})
            try:
                raw, _ = self.transport.small(url, limit=32 * 1024, headers={"Accept": "application/dns-json"})
                for item in json.loads(raw).get("Answer", []):
                    if item.get("type") == kind and public_ip(item["data"]):
                        result = item["data"]
                        break
            except (OSError, MediaError, ValueError, TypeError, KeyError):
                continue
            if result:
                break
        with self.lock:
            if len(self.answers) >= 1024:
                self.answers.clear()
            self.answers[host] = (time.monotonic() + (60 if result else 5), result)
        return result

    def close(self):
        self.closing.set()
        self.healthy.clear()
        self._interrupt()
        self.shutdown()
        self.server_close()


class ProxyHandler(socketserver.BaseRequestHandler):
    def handle(self):
        gate = self.server
        if not gate.connections.acquire(blocking=False):
            return
        local = self.request
        local.settimeout(5)
        with gate.lock:
            gate.sockets.add(local)
        try:
            self._serve(gate, local)
        except (OSError, ValueError, MediaError, http.client.HTTPException):
            pass
        finally:
            with gate.lock:
                gate.sockets.discard(local)
            gate.connections.release()

    @staticmethod
    def _serve(gate, local):
        data = bytearray()
        while b"\r\n\r\n" not in data and len(data) < 16 * 1024:
            block = local.recv(4096)
            if not block:
                return
            data.extend(block)
        head, separator, tail = data.partition(b"\r\n\r\n")
        if not separator:
            return
        first, *headers = head.decode("latin1").split("\r\n")
        method, target, version = first.split(" ")
        token = base64.b64encode(gate.credentials.encode()).decode("ascii")
        if not any(h.partition(":")[0].lower() == "proxy-authorization" and
                   h.partition(":")[2].strip() == "Basic " + token for h in headers):
            local.sendall(b'HTTP/1.1 407 Proxy Authentication Required\r\n'
                          b'Proxy-Authenticate: Basic realm="BT"\r\nContent-Length: 0\r\n\r\n')
            return
        if method == "CONNECT":
            route = urlsplit("//" + target)
            if route.path or route.query or route.fragment or not route.port:
                return
        elif method in ("GET", "HEAD") and filter_trackers([target], udp=False):
            route = gate.tracker_request(urlsplit(target))
            if route is None:
                return
        else:
            return
        if "@" in route.netloc or not gate.healthy.is_set() or gate.closing.is_set():
            return
        address = gate.resolve(route.hostname)
        if not address:
            return
        with gate.tunnel(address, route.port or 80) as upstream:
            if gate.closing.is_set():
                return
            if method == "CONNECT":
                local.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                upstream.sendall(tail)
            else:
                path = route.path or "/"
                if route.query:
                    path += "?" + route.query
                safe = [h for h in headers if h.partition(":")[0].lower() not in
                        ("proxy-authorization", "proxy-connection", "connection")]
                request = "\r\n".join([f"{method} {path} {version}", *safe, "Connection: close", "", ""])
                upstream.sendall(request.encode("latin1") + tail)
            while gate.healthy.is_set() and not gate.closing.is_set():
                if isinstance(upstream, ssl.SSLSocket) and upstream.pending():
                    ready = [upstream]
                else:
                    ready, _, _ = select.select([local, upstream], [], [], 1)
                for source in ready:
                    block = source.recv(65536)
                    if not block:
                        return
                    (upstream if source is local else local).sendall(block)


class TorrentSession:
    def __init__(self, lt, root, notify):
        self.lt, self.root, self.notify = lt, Path(root).absolute(), notify
        self.ready = {"version": lt.__version__, "pid": os.getpid()}
        self.config = {key: TORRENT_DEFAULTS[name] for key, name in LIMITS.items()} | {
            "networkEnabled": False, "enableDht": False, "proxy": None,
        }
        self.configured = False
        self.loopback = os.environ.get("SHIYING_TORRENT_ALLOW_LOOPBACK") == "1"
        self.handles, self.proxy = {}, None
        self.session = self._session(self.config)

    @staticmethod
    def _default_interfaces(port):
        ips = detect_outbound_ips()
        if not ips:
            return f"0.0.0.0:{port},[::]:{port}", ""
        listen = ",".join(f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}" for ip in ips)
        return listen, ",".join(ips)

    def _session(self, config):
        online = config["networkEnabled"]
        direct = online and self.proxy is None
        local_test = self.loopback and direct
        dht = direct and config["enableDht"] and not local_test
        port = config["port"]
        if local_test:
            listen, outgoing = f"127.0.0.1:{port}", ""
        elif direct:
            listen, outgoing = self._default_interfaces(port)
        else:
            listen, outgoing = "", ""
        category = self.lt.alert.category_t
        settings = OFFLINE_SETTINGS | proxy_settings(self.proxy.native_url if self.proxy else None) | {
            "listen_interfaces": listen,
            "outgoing_interfaces": outgoing,
            "enable_dht": dht,
            "dht_bootstrap_nodes": DHT_BOOTSTRAP_NODES if dht else "",
            "enable_upnp": direct and not local_test,
            "enable_natpmp": direct and not local_test,
            "prefer_udp_trackers": direct,
            "announce_to_all_trackers": True,
            "announce_to_all_tiers": True,
            "enable_outgoing_tcp": online, "enable_incoming_tcp": direct,
            "enable_outgoing_utp": direct, "enable_incoming_utp": direct,
            "anonymous_mode": self.proxy is not None,
            "auto_sequential": False,
            # The tracker adapter filters the ultimate address after resolving it
            # through the proxy. The native filter would reject the adapter itself.
            "apply_ip_filter_to_trackers": self.proxy is None,
            "upload_rate_limit": config["uploadLimitKbps"] * 1000,
            "download_rate_limit": config["downloadLimitKbps"] * 1000,
            "alert_mask": (category.status_notification | category.storage_notification |
                           category.error_notification | category.tracker_notification),
        }
        if online and not local_test:
            # Prefer encrypted peer handshakes (MSE/PE) so residential ISPs do not
            # silently drop plaintext BitTorrent handshakes.
            settings |= {
                "out_enc_policy": 0,   # pe_forced
                "in_enc_policy": 1,    # pe_enabled
                "allowed_enc_level": 3,  # pe_both
                "prefer_rc4": True,
            }
        session = self.lt.session(settings)
        ip_filter = self.lt.ip_filter()
        if local_test:
            ip_filter.add_rule("0.0.0.0", "255.255.255.255", 1)
            ip_filter.add_rule("::", "ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", 1)
            ip_filter.add_rule("127.0.0.0", "127.255.255.255", 0)
            ip_filter.add_rule("::1", "::1", 0)
            ip_filter.add_rule("::ffff:127.0.0.0", "::ffff:127.255.255.255", 0)
        else:
            for value in BLOCKED:
                network = ipaddress.ip_network(value)
                ip_filter.add_rule(str(network.network_address), str(network.broadcast_address), 1)
        session.set_ip_filter(ip_filter)
        return session

    def configure(self, payload):
        if payload.keys() - self.config.keys():
            raise ValueError("Unknown torrent setting")
        config = self.config | payload
        torrent_settings({name: config[key] for key, name in LIMITS.items()})
        if any(type(config[key]) is not bool for key in ("networkEnabled", "enableDht")):
            raise ValueError("Invalid torrent network setting")
        if config["proxy"] is not None:
            config["proxy"] = parse_proxy(config["proxy"])
        if config != self.config:
            if self.handles:
                raise WorkerError("SESSION_BUSY", "切换磁力网络前必须移除现有句柄")
            self.close()
            self.proxy = TcpProxy(config["proxy"]) if config["networkEnabled"] and config["proxy"] else None
            self.session = self._session(config)
        self.config = config
        self.configured = True
        return self.status()

    def status(self):
        settings = self.session.get_settings()
        listening = (self.proxy is None and settings["enable_incoming_tcp"] and self.session.is_listening())
        return {
            "configured": self.configured, "networkEnabled": self.config["networkEnabled"],
            "dhtEnabled": settings["enable_dht"], "listening": listening,
            "listenPort": self.session.listen_port() if listening else 0,
            "port": self.config["port"], "proxyConfigured": bool(settings["proxy_type"]),
            "proxyError": self.proxy is not None and not self.proxy.healthy.is_set(),
            "lsdEnabled": settings["enable_lsd"], "utpEnabled": settings["enable_outgoing_utp"],
            "upnpEnabled": settings["enable_upnp"], "natPmpEnabled": settings["enable_natpmp"],
            "listenInterfaces": settings["listen_interfaces"],
            "proxyPeers": settings["proxy_peer_connections"], "proxyTrackers": settings["proxy_tracker_connections"],
            "proxyHostnames": settings["proxy_hostnames"], "ssrfMitigation": settings["ssrf_mitigation"],
            "validateHttpsTrackers": settings["validate_https_trackers"],
            "uploadLimitKbps": settings["upload_rate_limit"] // 1000,
            "downloadLimitKbps": settings["download_rate_limit"] // 1000,
            "torrentCount": len(self.handles),
        }

    @staticmethod
    def _identity(payload):
        task, generation = payload.get("taskId"), payload.get("generation")
        if not isinstance(task, str) or str(UUID(task)) != task or type(generation) is not int or generation < 1:
            raise ValueError("Invalid task identity")
        return task, generation

    def _get(self, payload):
        task, generation = self._identity(payload)
        record = self.handles.get(task)
        if record is None or record["generation"] != generation:
            raise WorkerError("NO_HANDLE", "磁力句柄不存在或代次已改变")
        return record

    def _path(self, task):
        path = checked_path(self.root / "torrents" / task / "payload")
        for folder, dirs, files in os.walk(path):
            parent = Path(folder)
            for name in dirs:
                checked_path(parent / name)
            for name in files:
                item = checked_path(parent / name, file=True)
                if item.stat().st_nlink != 1:
                    raise ValueError("Unexpected hard link in torrent payload")
        return str(path)

    def _allowed_trackers(self, values):
        if self.loopback and self.proxy is None:
            return []
        return filter_trackers(values, udp=self.proxy is None)

    def _tracker_routes(self, values):
        return [self.proxy.tracker_url(url) if self.proxy else url for url in self._allowed_trackers(values)]

    def _network_flags(self, private):
        flags = self.lt.torrent_flags
        result = flags.apply_ip_filter | flags.disable_lsd
        if private or self.proxy or self.loopback:
            result |= flags.disable_dht
        if private:
            result |= flags.disable_pex
        return result

    def _options(self, task, info, magnet, resume):
        lt = self.lt
        params = lt.add_torrent_params()
        native = lt.torrent_info(info["torrentBytes"]) if info else None
        if info:
            self._native_manifest(native, info)
        hashes = native.info_hashes() if info else lt.parse_magnet_uri(magnet["uri"]).info_hashes
        if resume and info:
            try:
                restored = lt.read_resume_data(base64.b64decode(resume, validate=True))
                if all(str(getattr(restored.info_hashes, kind)) == str(getattr(hashes, kind))
                       for kind in ("v1", "v2")):
                    loopback = self.loopback and self.proxy is None
                    restored.peers = _resume_endpoints(restored.peers, loopback=loopback)
                    restored.banned_peers = _resume_endpoints(restored.banned_peers, loopback=loopback)
                    restored.dht_nodes = (
                        _resume_endpoints(restored.dht_nodes, loopback=False)
                        if self.config["enableDht"] and not (info["isPrivate"] or self.proxy or self.loopback) else [])
                    params = restored
            except (RuntimeError, ValueError):
                pass
        params.save_path = self._path(task)
        # An empty relative path keeps the partfile beside the payload tree.
        params.part_file_dir = ""
        params.storage_mode = lt.storage_mode_t.storage_mode_sparse
        params.renamed_files, params.url_seeds, params.http_seeds = {}, [], []
        params.file_priorities, params.piece_priorities = [], []
        params.tracker_tiers, params.trackers = [], []
        params.name, params.trackerid = "", ""
        flags = lt.torrent_flags
        params.flags = (flags.default_dont_download | flags.paused |
                        flags.override_trackers | flags.override_web_seeds | flags.duplicate_is_error |
                        self._network_flags(info["isPrivate"] if info else False))
        if info:
            params.flags |= flags.upload_mode
            params.ti = native
        params.info_hashes = hashes
        return params

    @staticmethod
    def _native_manifest(native, info):
        if native.num_pieces() > MAX_PIECES or native.priv() != info["isPrivate"] or native.ssl_cert():
            raise ValueError("Invalid native metadata")
        ids = native.info_hashes()
        for key, value in (("infohashV1", str(ids.v1)), ("infohashV2", str(ids.v2))):
            if info[key] is not None and info[key] != value:
                raise ValueError("Native torrent hash differs")
        storage = native.files()
        if storage.num_files() > MAX_FILES * 2:
            raise ValueError("Native file count exceeds limit")
        records = [
            {"path": storage.file_path(i).replace(os.sep, "/"), "size": storage.file_size(i),
             "pad": bool(storage.file_flags(i) & storage.flag_pad_file)}
            for i in range(storage.num_files())
        ]
        actual_files = validate_manifest([f for f in records if not f["pad"]], piece_count=native.num_pieces())
        expected = [(f["path"], f["size"]) for f in info["files"] if not f["pad"]]
        actual = [(f["path"], f["size"]) for f in actual_files]
        if expected != actual:
            raise ValueError("Native torrent files differ from validated paths")
        # Native v2 alignment entries are virtual zeros. For a single v2 file
        # libtorrent can report an artificial path such as file.bin/.pad/12288.
        # Declared padding paths have already passed the original manifest check.
        ordinary = iter(actual_files)
        native_files = []
        for index, file in enumerate(records):
            entry = validate_manifest([file])[0] if file["pad"] else next(ordinary)
            native_files.append(entry | {"index": index})
        return native_files

    def add_metadata(self, payload):
        task, generation = self._identity(payload)
        if task in self.handles:
            raise WorkerError("SESSION_BUSY", "磁力句柄已存在")
        raw, uri = payload.get("torrent"), payload.get("uri")
        if (raw is None) == (uri is None):
            raise ValueError("Expected exactly one torrent source")
        info = parse_torrent_bytes(base64.b64decode(raw, validate=True)) if raw else None
        magnet = parse_magnet(uri) if uri else None
        params = self._options(task, info, magnet, payload.get("resume"))
        if info is not None:
            info["trackers"] = self._allowed_trackers(payload.get("trackers", info["trackers"]))
        else:
            params.trackers = self._tracker_routes([
                *magnet["trackers"], *payload.get("trackers", []), *payload.get("extraTrackers", []),
            ])
            params.tracker_tiers = [0] * len(params.trackers)
        handle = self.session.add_torrent(params)
        record = {"taskId": task, "generation": generation, "handle": handle, "info": info,
                  "magnet": magnet, "selected": False, "run": info is None, "networkPaused": False,
                  "extraTrackers": [] if info and info["isPrivate"] else payload.get("extraTrackers", []),
                  "finished": False}
        self.handles[task] = record
        if info:
            info["files"] = self._native_manifest(handle.torrent_file(), info)
            return self._metadata_payload(record)
        self._run(record)
        return {}

    @staticmethod
    def _metadata_payload(record, *, data=False):
        info = record["info"]
        result = {key: info[key] for key in
                  ("infohashV1", "infohashV2", "title", "isPrivate", "isMultiFile", "pieceLength", "files")}
        result |= {key: record[key] for key in ("taskId", "generation")}
        if data:
            result["torrent"] = base64.b64encode(info["torrentBytes"]).decode("ascii")
        return result

    def _metadata(self, record):
        handle = record["handle"]
        handle.pause()
        try:
            native = handle.torrent_file()
            info = parse_torrent_bytes(b"d4:info" + native.info_section() + b"e")
            for key in ("infohashV1", "infohashV2"):
                if record["magnet"][key] and record["magnet"][key] != info[key]:
                    raise ValueError("Magnet hash differs from the metadata")
            info["files"] = self._native_manifest(native, info)
            info["trackers"] = self._allowed_trackers(record["magnet"]["trackers"])
            handle.set_flags(self._network_flags(info["isPrivate"]))
            self._replace_trackers(handle, info["trackers"])
            if info["isPrivate"]:
                record["extraTrackers"] = []
            record["info"], record["run"] = info, False
            self.notify("metadata", self._metadata_payload(record, data=True))
        except (ValueError, TypeError, RuntimeError, AttributeError):
            self.remove(record)
            self.notify("fault", {"taskId": record["taskId"], "generation": record["generation"],
                                  "code": "INVALID_METADATA", "message": "磁力元数据未通过安全校验"})

    def _replace_trackers(self, handle, trackers):
        items = []
        for tier, url in enumerate(self._tracker_routes(trackers)):
            entry = self.lt.announce_entry(url)
            entry.tier = tier
            items.append(entry)
        handle.replace_trackers(items)

    def apply_selection(self, payload):
        record = self._get(payload)
        handle, info = record["handle"], record["info"]
        priorities, sequential = payload.get("priorities"), payload.get("sequential", False)
        if (info is None or not isinstance(priorities, list) or len(priorities) != len(info["files"])
                or type(sequential) is not bool or not any(priorities)
                or any(type(p) is not int or p not in (0, 4) or p and info["files"][i]["pad"]
                       for i, p in enumerate(priorities))):
            raise ValueError("Invalid torrent file priorities")
        record["run"] = False
        handle.pause()
        handle.prioritize_files(priorities)
        deadline = time.monotonic() + 10
        while list(handle.get_file_priorities()) != priorities:
            if time.monotonic() >= deadline:
                raise RuntimeError("File priorities were not applied")
            self.session.wait_for_alert(100)
            for alert in self.session.pop_alerts():
                self._alert(alert)
        flags = self.lt.torrent_flags
        handle.set_flags(self._network_flags(info["isPrivate"]))
        if not info["isPrivate"]:
            handle.unset_flags(flags.disable_pex)
        if sequential:
            handle.set_flags(flags.sequential_download)
        else:
            handle.unset_flags(flags.sequential_download)
        trackers = info["trackers"]
        if not info["isPrivate"]:
            trackers = [*trackers, *record["extraTrackers"]]
        self._replace_trackers(handle, trackers)
        if payload.get("seedOnly") is not True:
            handle.unset_flags(flags.upload_mode)
        record["selected"] = True
        storage = handle.torrent_file().files()
        spans = []
        for index, priority in enumerate(priorities):
            size = storage.file_size(index)
            if priority and size:
                offset = storage.file_offset(index)
                length = storage.piece_length()
                start, end = offset // length, (offset + size - 1) // length + 1
                if spans and spans[-1][1] >= start:
                    spans[-1] = (spans[-1][0], max(spans[-1][1], end))
                else:
                    spans.append((start, end))
        record["spans"], record["finished"] = spans, False
        record["run"] = payload.get("start", True) is True
        self._run(record)
        return {"filePriorities": priorities}

    def restore_handle(self, payload):
        result = self.add_metadata(payload)
        if "priorities" in payload:
            try:
                self.apply_selection(payload)
            except BaseException:
                self.remove(payload)
                raise
        return result

    def _run(self, record):
        handle = record["handle"]
        usable = self.config["networkEnabled"] and (self.proxy is None or self.proxy.healthy.is_set())
        pause = not (record["run"] and usable)
        if pause != handle.is_paused():
            (handle.pause if pause else handle.resume)()
        record["networkPaused"] = not usable

    def pause(self, payload):
        record = self._get(payload)
        record["run"] = False
        record["handle"].pause()
        return {}

    def resume(self, payload):
        record = self._get(payload)
        record["run"] = True
        self._run(record)
        return {}

    def remove(self, payload):
        record = self._get(payload)
        record["handle"].pause()
        self.session.remove_torrent(record["handle"])
        del self.handles[record["taskId"]]
        return {}

    def save_resume(self, payload):
        handle = self._get(payload)["handle"]
        handle.save_resume_data(handle.flush_disk_cache)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            self.session.wait_for_alert(100)
            saved = None
            for alert in self.session.pop_alerts():
                if getattr(alert, "handle", None) == handle and isinstance(
                        alert, (self.lt.save_resume_data_alert, self.lt.save_resume_data_failed_alert)):
                    if isinstance(alert, self.lt.save_resume_data_alert):
                        saved = self.lt.write_resume_data_buf(alert.params)
                    continue
                self._alert(alert)
            if saved:
                return {"resume": base64.b64encode(saved).decode("ascii")}
        raise WorkerError("RESUME", "保存磁力续传数据失败或超时")

    def _alert(self, alert):
        if not isinstance(alert, (self.lt.metadata_received_alert, self.lt.torrent_error_alert,
                                  self.lt.file_error_alert)):
            return
        for record in tuple(self.handles.values()):
            if alert.handle != record["handle"]:
                continue
            if isinstance(alert, self.lt.metadata_received_alert):
                if record["info"] is None:
                    self._metadata(record)
            else:
                print(f"TORRENT_STORAGE_FAILED: {alert.error.value()} {alert.error.message()}", file=sys.stderr)
                self.remove(record)
                self.notify("fault", {"taskId": record["taskId"], "generation": record["generation"],
                                      "code": "STORAGE", "message": "磁力数据读写失败"})
            break

    def tick(self):
        for alert in self.session.pop_alerts():
            self._alert(alert)
        dht_nodes = 0
        if (self.handles and self.proxy is None and not self.loopback
                and self.config["networkEnabled"] and self.config["enableDht"]):
            try:
                dht_nodes = int(self.session.status().dht_nodes or 0)
            except Exception:
                pass
        tasks = []
        for record in self.handles.values():
            self._run(record)
            handle = record["handle"]
            s = handle.status(0)
            ready = (record["selected"] and s.is_finished and s.total_wanted > 0
                     and s.total_wanted_done == s.total_wanted)
            if ready and not record["finished"]:
                pieces = handle.status(handle.query_pieces).pieces
                record["finished"] = all(end <= len(pieces) and all(pieces[start:end])
                                         for start, end in record["spans"])
            elif not ready:
                record["finished"] = False
            finished = record["finished"]
            state = "paused" if s.paused or record["networkPaused"] else str(s.state)
            tasks.append({
                "taskId": record["taskId"], "generation": record["generation"], "state": state,
                "wantedDone": s.total_wanted_done, "wantedTotal": s.total_wanted,
                "downloadRate": s.download_payload_rate, "uploadRate": s.upload_payload_rate,
                "numPeers": s.num_peers, "numSeeds": s.num_seeds, "totalUpload": s.all_time_upload,
                "listPeers": int(getattr(s, "list_peers", 0) or 0),
                "handshakedPeers": _handshaked_peers(handle),
                "workingTrackers": _working_trackers(handle), "dhtNodes": dht_nodes,
                "totalDownload": s.all_time_download, "sessionUpload": s.total_payload_upload,
                "sessionDownload": s.total_payload_download, "hasMetadata": record["info"] is not None,
                "selectedFinished": finished, "activeSeed": finished and state != "paused",
                "proxyError": self.proxy is not None and record["networkPaused"],
            })
        if tasks:
            self.notify("tick", {"tasks": tasks})

    def connect_test_peer(self, payload):
        if not self.loopback or self.proxy is not None or not self.config["networkEnabled"]:
            raise WorkerError("UNKNOWN_COMMAND", "Unknown torrent command")
        host, port = payload.get("host"), payload.get("port")
        if not ipaddress.ip_address(host).is_loopback or type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Invalid loopback peer")
        self._get(payload)["handle"].connect_peer((host, port))
        return {}

    def close(self):
        if self.session is not None:
            self.session.pause()
            self.handles.clear()
            self.session = None
        if self.proxy is not None:
            self.proxy.close()
            self.proxy = None


def emit(kind, req_id, payload):
    sys.stdout.write(json.dumps({"v": PROTOCOL_VERSION, "type": kind, "reqId": req_id,
                                 "payload": payload}, separators=(",", ":"), allow_nan=False) + "\n")
    sys.stdout.flush()


def error(req_id, code, message):
    emit("error", req_id, {"code": code, "message": message})


def _read_requests(requests):
    try:
        while line := sys.stdin.buffer.readline(MAX_REQUEST + 1):
            requests.put(line)
            if len(line) > MAX_REQUEST:
                break
    finally:
        requests.put(None)


def run_worker_loop(root):
    try:
        lt, _, _ = load_libtorrent(root / "extensions" / "torrent" / VERSION)
        torrent = TorrentSession(lt, root, lambda kind, payload: emit(kind, None, payload))
    except Exception as exc:
        print(f"TORRENT_WORKER_START_FAILED: {type(exc).__name__}", file=sys.stderr)
        return 1

    requests = queue.Queue(maxsize=4)
    Thread(target=_read_requests, args=(requests,), daemon=True).start()
    try:
        emit("ready", None, torrent.ready)
        handlers = {
            "ready": ("ready", lambda _: torrent.ready), "ping": ("pong", lambda _: {}),
            "configure": ("configured", torrent.configure), "status": ("status", lambda _: torrent.status()),
            "add_metadata": ("add_metadata", torrent.add_metadata),
            "apply_selection": ("apply_selection", torrent.apply_selection),
            "restore_handle": ("restore_handle", torrent.restore_handle),
            "pause": ("pause", torrent.pause), "resume": ("resume", torrent.resume),
            "stop_seed": ("stop_seed", torrent.remove), "remove": ("remove", torrent.remove),
            "save_resume": ("save_resume", torrent.save_resume),
            "connect_test_peer": ("connect_test_peer", torrent.connect_test_peer),
        }
        next_tick = time.monotonic()
        while True:
            now = time.monotonic()
            if now >= next_tick:
                torrent.tick()
                next_tick = now + 1
            try:
                line = requests.get(timeout=max(0, next_tick - time.monotonic()))
            except queue.Empty:
                continue
            if line is None:
                break
            if len(line) > MAX_REQUEST:
                error(None, "INVALID_REQUEST", "Torrent request is too large")
                return 2
            try:
                request = json.loads(line)
            except (ValueError, RecursionError):
                error(None, "INVALID_REQUEST", "Expected a JSON object")
                continue
            request = request if isinstance(request, dict) else {}
            req_id = request.get("reqId")
            kind, payload = request.get("type"), request.get("payload", {})
            if (not isinstance(req_id, str) or not 1 <= len(req_id) <= 128
                    or type(request.get("v")) is not int or request["v"] != PROTOCOL_VERSION
                    or not isinstance(kind, str) or not isinstance(payload, dict)):
                error(req_id if isinstance(req_id, str) and len(req_id) <= 128 else None,
                      "INVALID_REQUEST", "Invalid torrent request envelope")
                continue
            if kind == "shutdown":
                torrent.close()
                emit("shutdown", req_id, {})
                return 0
            if kind == "save_resume" and not payload:
                error(req_id, "NOT_IMPLEMENTED", "The legacy command requires a task identity")
                continue
            if kind not in handlers:
                error(req_id, "UNKNOWN_COMMAND", "Unknown torrent command")
                continue
            response, handler = handlers[kind]
            try:
                emit(response, req_id, handler(payload))
            except WorkerError as exc:
                error(req_id, exc.code, str(exc))
            except (ValueError, TypeError, KeyError):
                error(req_id, "INVALID_CONFIG" if kind == "configure" else "INVALID_TORRENT",
                      "磁力配置或元数据无效")
            except (RuntimeError, OSError, MediaError) as exc:
                print(f"TORRENT_WORKER_COMMAND_FAILED: {kind} {type(exc).__name__}", file=sys.stderr)
                error(req_id, "SESSION_ERROR", "磁力引擎无法完成该操作")
    except Exception as exc:
        print(f"TORRENT_WORKER_LOOP_FAILED: {type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        torrent.close()
    return 0
