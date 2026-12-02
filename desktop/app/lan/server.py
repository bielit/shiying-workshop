import asyncio
import hashlib
import ipaddress
import json
import os
import socket
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

from shared.engine.contracts import read
from shared.engine.errors import MediaError
from shared.engine.ipc import validate
from shared.engine.policy import normalize, parts

from .library import byte_range, open_asset, page
from .pairing import ApiError
from ..repository import Conflict, dump

PRIVATE = tuple(ipaddress.ip_network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
OPENAPI = read("lan-v1.openapi.json")
MAX_BODY = 128 * 1024


def private_ip(host):
    try:
        ip = ipaddress.IPv4Address(host)
        return ip if any(ip in network for network in PRIVATE) else None
    except (ValueError, TypeError):
        return None


@dataclass(frozen=True)
class Network:
    address: str
    prefix: int

    def permits(self, host):
        ip = private_ip(host)
        subnet = ipaddress.ip_network(f"{self.address}/{self.prefix}", strict=False)
        return bool(private_ip(self.address) and ip and ip in subnet and ip != subnet.broadcast_address)


def private_networks():
    if os.name != "nt":
        return linux_networks()
    script = """
$ErrorActionPreference='Stop'
$physical = @(Get-NetAdapter -Physical | Where-Object Status -eq Up | ForEach-Object ifIndex)
$profiles = @(Get-NetConnectionProfile | Where-Object NetworkCategory -eq Private | ForEach-Object InterfaceIndex)
@(Get-NetIPAddress -AddressFamily IPv4 -AddressState Preferred |
 Where-Object { $_.InterfaceIndex -in $physical -and $_.InterfaceIndex -in $profiles } |
 Select-Object IPAddress,PrefixLength) | ConvertTo-Json -Compress
"""
    try:
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True,
                                timeout=6, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        data = json.loads(result.stdout or "[]")
        rows = [data] if isinstance(data, dict) else data
        return [Network(row["IPAddress"], row["PrefixLength"]) for row in rows if private_ip(row["IPAddress"])]
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


def linux_networks():
    try:
        result = subprocess.run(["ip", "-j", "-4", "address", "show", "up", "scope", "global"],
                                capture_output=True, check=True, timeout=3)
        return [Network(addr["local"], addr["prefixlen"]) for interface in json.loads(result.stdout)
                for addr in interface.get("addr_info", ()) if private_ip(addr["local"])]
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


def uuid_value(value):
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise ApiError(422, "PARAMETER", "请求编号无效。") from None


def error_response(exc):
    from fastapi.responses import JSONResponse
    headers = {"WWW-Authenticate": "Bearer"} if exc.status == 401 else {}
    return JSONResponse({"code": exc.code, "message": exc.message, "retryable": exc.status == 429},
                        status_code=exc.status, headers=headers)


def make_app(repo, pairing, network, active=lambda: True, port=8765, destination=lambda: None):
    from fastapi import APIRouter, FastAPI, Request
    from fastapi.responses import Response, StreamingResponse
    from starlette.concurrency import run_in_threadpool
    from starlette.middleware import Middleware

    class LocalOnly:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] == "http":
                headers = dict(scope["headers"])
                host = headers.get(b"host", b"").decode("latin-1")
                if (not active() or not scope.get("client") or not network.permits(scope["client"][0])
                        or host not in (network.address, f"{network.address}:{port}") or b"origin" in headers):
                    response = error_response(ApiError(403, "FORBIDDEN", "只允许同一可信无线网内的手机连接。"))
                    await response(scope, receive, send)
                    return
            await self.app(scope, receive, send)

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False,
                  middleware=[Middleware(LocalOnly)])
    router = APIRouter()

    @app.exception_handler(ApiError)
    async def handle(_, exc):
        return error_response(exc)

    @app.exception_handler(404)
    async def missing(_, __):
        return error_response(ApiError(404, "NOT_FOUND", "没有找到这个请求。"))

    @app.exception_handler(405)
    async def method(_, __):
        return error_response(ApiError(405, "PARAMETER", "这个操作方式不受支持。"))

    @app.exception_handler(Exception)
    async def failure(_, __):
        return error_response(ApiError(500, "ENGINE", "电脑暂时无法处理这项请求。"))

    def auth(request):
        if not active():
            raise ApiError(401, "UNAUTHORIZED", "手机连接已关闭。")
        return pairing.authenticate(request.headers.get("Authorization", ""))

    async def body(request, route):
        schema = OPENAPI["paths"][route]["post"]["requestBody"]["content"]["application/json"]["schema"]
        raw = bytearray()
        try:
            if request.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
                raise ValueError
            async for chunk in request.stream():
                if len(chunk) + len(raw) > MAX_BODY:
                    raise ValueError
                raw.extend(chunk)
            data = json.loads(raw, parse_constant=lambda _: None)
            validate(data, schema)
            return data
        except (ValueError, MediaError):
            raise ApiError(422, "PARAMETER", "请检查提交的内容和选项。") from None

    @router.post("/pair", status_code=201)
    async def pair(request: Request):
        data = await body(request, "/pair")
        if not active():
            raise ApiError(403, "FORBIDDEN", "手机连接已关闭。")
        return await run_in_threadpool(pairing.pair, data["code"], data["deviceName"])

    @router.post("/jobs", status_code=202)
    async def submit(request: Request):
        device = auth(request)
        idem = uuid_value(request.headers.get("Idempotency-Key"))
        data = await body(request, "/jobs")
        if not 1 <= len(data["urls"]) <= 100 or data.get("cover", "preview") not in ("preview", "save"):
            raise ApiError(422, "PARAMETER", "每批可提交一到一百条链接，请检查封面选项。")
        inputs = []
        seen = set()
        for value in data["urls"]:
            try:
                if len(value) > 8192 or not value.startswith(("http://", "https://")):
                    raise MediaError("INVALID_URL")
                url, index = normalize(value)
                original = url + (f"/video/{index}" if index else "")
                if original not in seen:
                    inputs.append(("url", parts(url).hostname, original))
                    seen.add(original)
            except (MediaError, ValueError):
                raise ApiError(422, "INVALID_URL", "请提交有效的网页或视频链接。") from None
        options = {key: val for key, val in data.items() if key != "urls"}
        folder = destination()
        if folder:
            options["destination"] = folder
        try:
            return await run_in_threadpool(repo.submit, inputs, options, device, idem,
                                           hashlib.sha256(dump(data).encode()).hexdigest())
        except Conflict:
            raise ApiError(409, "CONFLICT", "这个提交编号已用于另一批内容。") from None
        except PermissionError:
            raise ApiError(401, "UNAUTHORIZED", "手机连接已失效，请重新配对。") from None

    def owned_job(job_id, device):
        row = repo.job(uuid_value(job_id))
        if not row:
            raise ApiError(404, "NOT_FOUND", "任务找不到了。")
        if row["device"] != device:
            raise ApiError(403, "FORBIDDEN", "只能查看和操作这部手机提交的任务。")
        return row

    @router.get("/jobs")
    def jobs(request: Request):
        device = auth(request)
        batch = uuid_value(request.query_params.get("batchId"))
        row = repo.one("SELECT device FROM batches WHERE id=?", (batch,))
        if not row:
            raise ApiError(404, "NOT_FOUND", "这批任务找不到了。")
        if row["device"] != device:
            raise ApiError(403, "FORBIDDEN", "只能查看这部手机提交的任务。")
        return {"items": [repo.public(job) for job in repo.snapshot(batch, device)]}

    @router.get("/jobs/{jobId}")
    def job(request: Request, jobId: str):
        return repo.public(owned_job(jobId, auth(request)))

    @router.post("/jobs/{jobId}/actions", status_code=202)
    async def action(request: Request, jobId: str):
        device = auth(request)
        row = owned_job(jobId, device)
        data = await body(request, "/jobs/{jobId}/actions")
        auth(request)
        try:
            return {"state": repo.action(row["id"], data["action"], device)}
        except KeyError:
            raise ApiError(404, "NOT_FOUND", "任务找不到了。") from None
        except Conflict:
            raise ApiError(409, "CONFLICT", "任务当前无法执行这个操作。") from None

    @router.get("/assets")
    def assets(request: Request):
        auth(request)
        try:
            limit = int(request.query_params.get("limit", "30"))
        except ValueError:
            raise ApiError(422, "PARAMETER", "每页数量无效。") from None
        cursor = request.query_params.get("cursor")
        return page(repo, uuid_value(cursor) if cursor is not None else None, limit)

    @router.api_route("/assets/{id}/content", methods=["GET", "HEAD"])
    def content(request: Request, id: str):
        auth(request)
        row, path = open_asset(repo, uuid_value(id))
        size = row["size"]
        etag = '"' + row["sha256"] + '"'
        headers = {"ETag": etag, "Accept-Ranges": "bytes", "Cache-Control": "no-store",
                   "Content-Disposition": "attachment; filename*=UTF-8''" + quote(row["name"], safe="")}
        start, end, status = 0, size - 1, 200
        range_header = request.headers.get("Range")
        if range_header is not None and request.headers.get("If-Range", etag) == etag:
            try:
                start, end = byte_range(range_header, size)
            except ValueError:
                headers.update({"Content-Range": f"bytes */{size}", "Content-Length": "0"})
                return Response(status_code=416, headers=headers)
            status = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        headers["Content-Length"] = str(end - start + 1)
        if request.method == "HEAD":
            return Response(status_code=status, headers=headers, media_type=row["mime"])

        def stream():
            with path.open("rb") as file:
                file.seek(start)
                remaining = end - start + 1
                while remaining:
                    try:
                        auth(request)
                    except ApiError:
                        break
                    chunk = file.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        return StreamingResponse(stream(), status_code=status, headers=headers, media_type=row["mime"])

    @router.get("/events")
    async def events(request: Request):
        device = auth(request)
        try:
            since = int(request.headers.get("Last-Event-ID", "0"))
            if since < 0 or since > (1 << 63) - 1:
                raise ValueError
        except ValueError:
            raise ApiError(422, "PARAMETER", "任务更新的位置无效。") from None

        async def stream():
            cursor = since
            floor = repo.one("SELECT min(seq) AS seq FROM events WHERE device=?", (device,))["seq"]
            if cursor and floor and cursor < floor:
                yield "event: reset\ndata: {}\n\n"
                cursor = floor - 1
            heartbeat = time.monotonic() + 15
            while active() and not await request.is_disconnected():
                try:
                    auth(request)
                except ApiError:
                    break
                for row in repo.rows("SELECT seq,data FROM events WHERE device=? AND seq>? ORDER BY seq LIMIT 100",
                                     (device, cursor)):
                    if not active():
                        return
                    cursor = row["seq"]
                    yield f"id: {cursor}\nevent: job\ndata: {row['data']}\n\n"
                if time.monotonic() >= heartbeat:
                    heartbeat = time.monotonic() + 15
                    yield ": 心跳\n\n"
                await asyncio.sleep(.5)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store"})

    app.include_router(router, prefix="/api/v1")
    app.include_router(router, prefix="/api/lan/v1")
    return app


class LanServer:
    def __init__(self, repo, pairing, destination, changed=lambda: None):
        self.repo, self.pairing, self.destination, self.changed = repo, pairing, destination, changed
        self.lock = threading.RLock()
        self.server = None
        self.thread = None
        self.listener = None
        self.network = None
        self.port = None
        self.done = threading.Event()

    def start(self, network, port):
        import uvicorn
        with self.lock:
            if self.thread and self.thread.is_alive():
                raise RuntimeError("请先关闭当前手机连接。")
            if network not in private_networks() or not 1024 <= port <= 65535:
                raise RuntimeError("请选择可信家庭网络的地址，并填写有效端口。")
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                listener.bind((network.address, port))
                listener.listen(32)
                self.done = threading.Event()
                active = self.done
                app = make_app(self.repo, self.pairing, network, lambda: not active.is_set(),
                               port, self.destination)
                server = uvicorn.Server(uvicorn.Config(app, host=network.address, port=port,
                    proxy_headers=False, access_log=False, log_config=None, timeout_graceful_shutdown=1,
                    server_header=False, ws="none", limit_concurrency=24))
            except BaseException:
                listener.close()
                raise
            self.server, self.listener, self.network, self.port = server, listener, network, port
            self.thread = threading.Thread(target=self._serve, args=(server, listener, active), daemon=True)
            self.thread.start()
            threading.Thread(target=self._watch, args=(network, active), daemon=True).start()
        self.changed()

    def _serve(self, server, listener, done):
        try:
            server.run(sockets=[listener])
        finally:
            done.set()
            listener.close()
            self.pairing.reset()
            self.changed()

    def _watch(self, network, done):
        while not done.wait(2):
            if network not in private_networks():
                with self.lock:
                    if self.done is done:
                        self.stop()
                break

    def stop(self):
        with self.lock:
            self.done.set()
            self.pairing.reset()
            if self.server:
                self.server.should_exit = True
        self.changed()

    def running(self):
        return bool(self.thread and self.thread.is_alive() and not self.done.is_set())

    def close(self):
        self.stop()
        if self.thread:
            self.thread.join(timeout=3)
            if self.thread.is_alive():
                raise TimeoutError("手机监听未在停机时限内退出")
