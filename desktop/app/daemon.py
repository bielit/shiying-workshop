"""Own the OS data lock, private listener and lifetime of an EngineService."""
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import signal
import socket
import threading
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import TCPServer
from urllib.parse import urlsplit
from uuid import UUID

from shared.engine.errors import MediaError

from .automation.auth import AutoAuth, strong_password
from .config import prepare_data
from .engine_client import IPC_VERSION, MAX_REQUEST, PREFIX, EngineClient, EngineUnavailable, EngineVersionError, proof
from .lan.server import private_networks
from .platform_runtime import EngineLock, recover_worker_groups, secret_store
from .repository import Conflict, Repository
from .service import EngineService

LOG = logging.getLogger(__name__)
AUTO_HTTP_DEFAULTS = {"enabled": False, "mode": "loopback", "address": "", "port": 8766,
                      "baseUrl": "", "sslCertFile": "", "sslKeyFile": ""}


class AutoListener:
    def __init__(self, engine):
        self.engine = engine
        self.lock = threading.RLock()
        self.current = None
        self.retired = []

    def _settings(self):
        with self.engine.settings.lock:
            saved = self.engine.settings.data.get("autoHttp")
        if saved is None:
            return AUTO_HTTP_DEFAULTS.copy()
        if type(saved) is not dict or saved.keys() - AUTO_HTTP_DEFAULTS.keys():
            raise ValueError("自动化监听配置无效。")
        return AUTO_HTTP_DEFAULTS | saved

    @staticmethod
    def _validate(settings):
        mode, port = settings["mode"], settings["port"]
        if (mode not in ("loopback", "lan", "public") or type(port) is not int or not 1024 <= port <= 65535
                or type(settings["enabled"]) is not bool
                or any(type(settings[field]) is not str for field in ("address", "baseUrl", "sslCertFile", "sslKeyFile"))):
            raise ValueError("自动化监听配置无效。")

    def _preflight(self, settings):
        self._validate(settings)
        mode, port = settings["mode"], settings["port"]
        network = None
        cert, key = settings["sslCertFile"], settings["sslKeyFile"]
        tls = bool(cert and key)
        if mode in ("lan", "public"):
            credentials = self.engine.auto_auth.credentials()
            present = (credentials["passwordSet"], bool(credentials["adminKey"]))
            if mode == "public" and not all(present):
                raise ValueError("公网监听需要强管理员口令和管理员大钥匙。")
            if mode == "lan" and not any(present):
                raise ValueError("局域网监听需要管理员口令或管理员大钥匙。")
        if mode == "loopback":
            address = "127.0.0.1"
        elif mode == "lan":
            address = settings["address"]
            network = next((item for item in private_networks() if item.address == address), None)
            if network is None:
                raise ValueError("请选择本机可信网络的私有 IPv4 地址。")
        else:
            address = "0.0.0.0"
        if bool(cert) != bool(key) or tls and not all(Path(item).is_absolute() for item in (cert, key)):
            raise ValueError("请成对填写 TLS 证书和私钥的绝对路径。")
        if mode == "public":
            base = settings["baseUrl"]
            url = urlsplit(base)
            if (not tls or url.scheme != "https" or not url.hostname or url.username is not None
                    or url.hostname in {"0.0.0.0", "127.0.0.1", "localhost"} or url.netloc != url.netloc.lower()
                    or url.path not in ("", "/") or url.query or url.fragment
                    or url.port == 0 or base not in (f"https://{url.netloc}", f"https://{url.netloc}/")
                    or not re.fullmatch(r"(?:[a-z0-9.-]+|\[[a-f0-9:]+\])(?::[0-9]{1,5})?", url.netloc)):
                raise ValueError("公网监听需要服务端 TLS 和可达的 HTTPS 基址。")
            base = f"https://{url.netloc.removesuffix(':443')}"
        else:
            base = f"{'https' if tls else 'http'}://{address}:{port}"
        self.engine.auto_auth.prepare_listener()
        return {"mode": mode, "address": address, "port": port, "tls": tls, "baseUrl": base}, network

    def _open(self, settings, view, network):
        import uvicorn

        from .automation.api import make_app

        ready = threading.Event()
        app = make_app(self.engine, view["baseUrl"], view["mode"], network=network, active=ready.is_set)
        config = uvicorn.Config(app, host=view["address"], port=view["port"], proxy_headers=False,
                                access_log=False, log_config=None, server_header=False, ws="none",
                                lifespan="off", timeout_graceful_shutdown=1, limit_concurrency=48,
                                ssl_certfile=settings["sslCertFile"] or None, ssl_keyfile=settings["sslKeyFile"] or None)
        config.load()
        server = uvicorn.Server(config)
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        thread = None
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listener.bind((view["address"], view["port"]))
            listener.listen(48)

            def serve():
                try:
                    server.run(sockets=[listener])
                finally:
                    ready.clear()
                    listener.close()

            thread = threading.Thread(target=serve, name="automation-http", daemon=True)
            thread.start()
            deadline = time.monotonic() + 3
            while thread.is_alive() and not server.started and time.monotonic() < deadline:
                time.sleep(.025)
            if not thread.is_alive() or not server.started:
                raise OSError("自动化监听未能启动。")
            return server, thread, ready, view, settings
        except BaseException:
            server.should_exit = True
            listener.close()
            if thread and thread.is_alive():
                thread.join(timeout=2)
            raise

    @staticmethod
    def _retire(listener, wait=False):
        if listener:
            server, thread, ready, _, _ = listener
            ready.clear()
            server.should_exit = True
            if wait:
                thread.join(timeout=3)
                if thread.is_alive():
                    raise TimeoutError("自动化监听未在停机时限内退出。")

    def _apply(self, settings, *, force=False, persist=False):
        self._validate(settings)
        previous = self.current
        replacement = None
        if settings["enabled"] is True or force:
            view, network = self._preflight(settings)
            if previous and previous[4] == settings and previous[2].is_set():
                return self.state()
            if previous and previous[2].is_set():
                old = previous[3]
                if old["port"] == view["port"] and (
                    old["address"] == view["address"] or "0.0.0.0" in (old["address"], view["address"])
                ):
                    raise Conflict("新旧监听地址重叠，请选择其他端口以保留当前监听。")
            replacement = self._open(settings, view, network)
        try:
            if persist:
                self.engine.settings.update(autoHttp=settings)
        except BaseException:
            self._retire(replacement, wait=True)
            raise
        self.current = replacement
        if replacement:
            replacement[2].set()
        self._retire(previous)
        self.retired = [item for item in self.retired if item[1].is_alive()]
        if previous:
            self.retired.append(previous)
        return self.state()

    def start(self, force=False):
        with self.lock:
            return self._apply(self._settings(), force=force)

    def configure(self, changes):
        if type(changes) is not dict or changes.keys() - AUTO_HTTP_DEFAULTS.keys():
            raise ValueError("自动化监听配置无效。")
        with self.lock:
            settings = self._settings() | changes
            # Persist the currently forced listener if the same endpoint is being enabled.
            if self.current and self.current[2].is_set() and self.current[4] | {"enabled": True} == settings:
                if self.current[4] != settings:
                    self.engine.settings.update(autoHttp=settings)
                    self.current = (*self.current[:4], settings)
                return self.state()
            return self._apply(settings, persist=True)

    def state(self):
        with self.lock:
            current = self.current
            running = bool(current and current[2].is_set())
            settings = self._settings()
            configured = {key: settings[key] for key in ("enabled", "mode", "address", "port", "baseUrl")}
            configured["tlsConfigured"] = bool(settings["sslCertFile"] and settings["sslKeyFile"])
            if running:
                return {"running": True, "configured": configured} | current[3]
            return {"running": False, "mode": settings["mode"], "address": None,
                    "port": None, "tls": False, "baseUrl": None, "configured": configured}

    def close(self):
        with self.lock:
            listener, self.current = self.current, None
            retired, self.retired = self.retired, []
        self._retire(listener, wait=True)
        for item in retired:
            self._retire(item, wait=True)


class ControlServer(HTTPServer):
    allow_reuse_address = False

    def __init__(self, engine):
        self.engine = engine
        self.stop_requested = threading.Event()
        self.ledger = OrderedDict()
        super().__init__(("127.0.0.1", 0), ControlHandler, bind_and_activate=False)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            self.server_bind()
            self.server_activate()
        except BaseException:
            self.server_close()
            raise
        self.identity = {"port": self.server_port, "instanceId": engine.instance_id,
                         "ipcVersion": IPC_VERSION, "pid": os.getpid(), "token": secrets.token_hex(32)}

    def get_request(self):
        conn, peer = super().get_request()
        conn.settimeout(2)
        return conn, peer

    def server_bind(self):
        # Avoid the base class's reverse DNS lookup.
        TCPServer.server_bind(self)
        self.server_name = "127.0.0.1"
        self.server_port = self.server_address[1]

    def sync(self, body):
        since = body.get("revision") if body.get("instanceId") == self.engine.instance_id else None
        return self.engine.sync(since)

    def command(self, body):
        request_id, name, args = body["requestId"], body["name"], body["args"]
        if (str(UUID(request_id)) != request_id or not isinstance(name, str)
                or not isinstance(args, list) or len(args) > 6):
            raise ValueError
        if body.get("instanceId") not in (None, self.engine.instance_id):
            raise Conflict("后台引擎已经重启，请重新同步。")
        digest = hashlib.sha256(json.dumps([name, args], sort_keys=True).encode()).digest()
        if request_id in self.ledger:
            previous, status, result = self.ledger[request_id]
            if previous != digest:
                raise Conflict("请求编号已用于其他操作。")
        else:
            status, result = 200, None
            try:
                if name == "stop":
                    if len(args) != 1 or type(args[0]) is not bool:
                        raise ValueError
                    self.engine.begin_stop(args[0])
                    self.stop_requested.set()
                else:
                    result = self.engine.execute(name, args)
            except Exception as exc:
                status, result = error_reply(exc)
            self.ledger[request_id] = (digest, status, result)
            if len(self.ledger) > 1024:
                self.ledger.popitem(last=False)
        if status != 200:
            return status, result
        return 200, {"result": result, "sync": None if name == "stop" else self.sync(body)}


def error_reply(exc):
    if isinstance(exc, MediaError):
        return 400, {"error": {"kind": "media", "code": exc.code}}
    if isinstance(exc, Conflict):
        return 409, {"error": {"kind": "conflict", "message": str(exc) or "任务状态已改变。"}}
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        return 400, {"error": {"kind": "input", "message": "请求参数无效。"}}
    LOG.warning("后台控制命令失败：%s", type(exc).__name__)
    return 500, {"error": {"kind": "io", "message": "后台引擎无法完成操作，请检查本机设置或日志。"}}


class ControlHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Shiying"
    sys_version = ""
    challenged = False

    def log_message(self, *_):
        pass

    def allowed(self):
        return (self.client_address[0] == "127.0.0.1"
                and self.headers.get_all("Host") == [f"127.0.0.1:{self.server.server_port}"]
                and "Origin" not in self.headers and "Transfer-Encoding" not in self.headers)

    def reply(self, status, body, *, keep_alive=False):
        raw = json.dumps(body, ensure_ascii=True, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        if not keep_alive:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        match = re.fullmatch(PREFIX + r"/hello/([0-9a-f]{64})", self.path)
        if (not self.allowed() or "Content-Length" in self.headers or "Authorization" in self.headers
                or self.challenged or not match):
            self.reply(403, {})
            return
        identity = self.server.identity
        version, instance = identity["ipcVersion"], identity["instanceId"]
        self.challenged = True
        self.reply(200, {"instanceId": instance, "ipcVersion": version,
                         "appVersion": self.server.engine.product["version"],
                         "proof": proof(identity["token"], instance, version, match[1])}, keep_alive=True)

    def do_POST(self):
        auth = self.headers.get("Authorization", "").encode("latin-1")
        expected = ("Bearer " + self.server.identity["token"]).encode("ascii")
        if not self.allowed() or not self.challenged or not hmac.compare_digest(auth, expected):
            self.reply(403, {})
            return
        if self.server.stop_requested.is_set():
            self.reply(503, {})
            return
        try:
            length, = self.headers.get_all("Content-Length", ())
            if not length.isascii() or not length.isdecimal() or not 0 < int(length) <= MAX_REQUEST:
                raise ValueError
            if self.headers.get("Content-Type") != "application/json":
                raise ValueError
            body = json.loads(self.rfile.read(int(length)), parse_constant=lambda _: None)
            if not isinstance(body, dict):
                raise ValueError
            if self.path == PREFIX + "/sync":
                status, result = 200, self.server.sync(body)
            elif self.path == PREFIX + "/command":
                status, result = self.server.command(body)
            else:
                status, result = 404, {}
        except Exception as exc:
            status, result = error_reply(exc)
        self.reply(status, result)


def run_daemon(root, web_admin=False):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = EngineLock(root)
    deadline = time.monotonic() + 12
    client = EngineClient(root)
    while not lock.acquire():
        try:
            identity = client.request("hello", timeout=.5)
            if web_admin:
                client.command("auto_http_enable", instance=identity["instanceId"])
            return 0
        except EngineVersionError:
            raise
        except EngineUnavailable:
            if time.monotonic() >= deadline:
                raise EngineUnavailable("数据目录已锁定，无法确认已有引擎。")
            time.sleep(.08)
    discovery = client.discovery
    engine = server = server_thread = watchdog = None
    try:
        prepare_data(root)
        logging.basicConfig(filename=root / "logs" / "engine.log", encoding="utf-8",
                            level=logging.INFO, format="%(asctime)s %(message)s")
        recover_worker_groups(root)
        engine = EngineService(root)
        engine.auto_http = AutoListener(engine)
        engine.auto_http.start(force=web_admin)
        server = ControlServer(engine)
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: server.stop_requested.set())
        server_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .1}, daemon=True)
        server_thread.start()
        discovery.publish(server.identity)
        server.stop_requested.wait()
        return 0
    finally:
        if engine:
            # Bound even a stuck transport or publishing filesystem call at process level.
            watchdog = threading.Timer(19, os._exit, args=(1,))
            watchdog.daemon = True
            watchdog.start()
        try:
            if server_thread and server_thread.is_alive():
                server.shutdown()
                server_thread.join()
            if server:
                server.server_close()
            if engine:
                engine.close()
                discovery.remove(engine.instance_id)
        except Exception:
            LOG.exception("后台引擎关停失败")
            os._exit(1)
        finally:
            lock.close()
            if watchdog:
                watchdog.cancel()


def initialize_admin(root, password):
    strong_password(password)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock, client = EngineLock(root), EngineClient(root)
    deadline = time.monotonic() + 12
    try:
        while not lock.acquire():
            try:
                identity = client.request("hello", timeout=.5)
                client.command("auto_admin_rotate", password, False, instance=identity["instanceId"])
                return
            except EngineUnavailable:
                if time.monotonic() >= deadline:
                    raise EngineUnavailable("数据目录已锁定，无法确认已有引擎。")
                time.sleep(.08)
        prepare_data(root)
        _, transform = secret_store(root / "secrets")
        repo = Repository(root / "queue.sqlite3", lambda value: transform(value.encode("utf-8")),
                          lambda value: transform(value, decrypt=True).decode("utf-8"))
        try:
            AutoAuth(repo).rotate_admin(password)
        finally:
            repo.close()
    finally:
        lock.close()
