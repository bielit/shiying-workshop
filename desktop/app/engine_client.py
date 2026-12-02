"""Authenticated, proxy-free client for the loopback engine control plane."""
import hashlib
import hmac
import http.client
import json
import secrets
import time
from uuid import UUID, uuid4

from shared.engine.errors import MediaError

from .config import data_dir
from .platform_runtime import Discovery, EngineLock, start_engine

IPC_VERSION = 1
PREFIX = "/internal/v1"
MAX_REQUEST = 6 * 1024 * 1024


class EngineUnavailable(OSError):
    pass


class EngineVersionError(EngineUnavailable):
    pass


def proof(token, instance, version, challenge):
    data = f"Shiying internal server\n{instance}\n{version}\n{challenge}".encode("ascii")
    return hmac.new(bytes.fromhex(token), data, hashlib.sha256).hexdigest()


class EngineClient:
    def __init__(self, root):
        self.root = data_dir(root)
        self.discovery = Discovery(self.root)
        self.identity = None

    def request(self, route, data=None, *, identity=None, timeout=2):
        try:
            identity = identity if identity is not None else self.discovery.read()
            port, instance = identity["port"], identity["instanceId"]
            token, version = identity["token"], identity["ipcVersion"]
            if (type(port) is not int or not 1 <= port <= 65535 or str(UUID(instance)) != instance
                    or not isinstance(token, str) or len(token) != 64 or len(bytes.fromhex(token)) != 32
                    or type(version) is not int):
                raise ValueError
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
            try:
                challenge = secrets.token_hex(32)
                conn.connect()
                peer = conn.sock
                conn.request("GET", f"{PREFIX}/hello/{challenge}")
                hello = conn.getresponse()
                if hello.status != 200:
                    raise ValueError
                reply = json.loads(hello.read(4096))
                if (reply["ipcVersion"] != version or reply["instanceId"] != instance
                        or not hmac.compare_digest(reply["proof"], proof(token, instance, version, challenge))
                        or conn.sock is not peer):
                    raise ValueError
                if version != IPC_VERSION:
                    raise EngineVersionError(f"后台引擎通信版本为 {version}，桌面需要 {IPC_VERSION}。")
                if "appVersion" in reply:
                    identity = identity | {"appVersion": reply["appVersion"]}
                if route == "hello":
                    self.identity = identity
                    return identity
                conn.request("POST", PREFIX + "/" + route, json.dumps(data, ensure_ascii=True),
                             {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
                response = conn.getresponse()
                if response.status not in (200, 400, 409, 500):
                    raise ValueError
                reply = json.loads(response.read())
                self.identity = identity
            finally:
                conn.close()
        except EngineVersionError:
            raise
        except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException) as exc:
            raise EngineUnavailable("无法确认后台引擎连接。") from exc
        if "error" in reply:
            error = reply["error"]
            if error["kind"] == "media":
                raise MediaError(error["code"])
            if error["kind"] == "input":
                raise ValueError(error["message"])
            raise OSError(error["message"])
        return reply

    def wait_ready(self, timeout=12, process=None):
        deadline = time.monotonic() + timeout
        while True:
            try:
                return self.request("hello", timeout=.75)
            except EngineVersionError:
                raise
            except EngineUnavailable:
                if time.monotonic() >= deadline:
                    detail = f"（启动进程退出码 {process.returncode}）" if process and process.poll() is not None else ""
                    raise EngineUnavailable("等待后台引擎启动超时" + detail)
                time.sleep(.08)

    def attach(self):
        try:
            return self.request("hello", timeout=.75), None
        except EngineVersionError:
            raise
        except EngineUnavailable:
            child = start_engine(self.root)
            return self.wait_ready(process=child), child

    def sync(self, instance=None, revision=None):
        return self.request("sync", {"instanceId": instance, "revision": revision}, timeout=3)

    def command(self, name, *args, instance=None, revision=None, request_id=None):
        request_id = request_id or str(uuid4())
        body = {"name": name, "args": args, "requestId": request_id, "instanceId": instance, "revision": revision}
        # Retry an uncertain write once, using the same UUID and the same engine generation.
        try:
            identity = self.discovery.read()
        except (OSError, ValueError) as exc:
            raise EngineUnavailable("后台引擎尚未连接") from exc
        if instance is not None and identity.get("instanceId") != instance:
            raise EngineUnavailable("后台引擎已经重启，请在同步后重试")
        try:
            return self.request("command", body, identity=identity, timeout=9)
        except EngineVersionError:
            raise
        except EngineUnavailable:
            return self.request("command", body, identity=identity, timeout=9)

    def wait_stopped(self, instance, timeout=21):
        deadline = time.monotonic() + timeout
        lock = EngineLock(self.root)
        while time.monotonic() < deadline:
            if lock.acquire():
                lock.close()
                return
            try:
                if self.request("hello", timeout=.25)["instanceId"] != instance:
                    return
            except EngineUnavailable:
                pass
            time.sleep(.08)
        raise EngineUnavailable("后台引擎未在停机时限内释放数据目录")

    def stop(self, instance, *, idle_only=False):
        try:
            self.command("stop", idle_only, instance=instance)
        except EngineUnavailable:
            if idle_only:
                raise
            # The listener may have closed just after it received this command.
        self.wait_stopped(instance)
