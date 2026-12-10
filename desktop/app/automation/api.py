"""The public automation protocol and its isolated ASGI application."""
import hmac
import json
import re
from contextlib import contextmanager
from urllib.parse import quote, urlencode, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from shared.engine.errors import MediaError, redact_diagnostic

from ..lan.library import byte_range
from ..repository import Conflict
from ..torrent_policy import parse_magnet
from .auth import COOKIE, TOKEN, AccessError
from .jobs import error_view
from .store import instant, uuid_name

AUTO = "/api/auto/v1"
ACTIVE = {"queued", "running", "paused", "cancelling"}
SAFE_INLINE = {
    "video/mp4", "video/webm", "video/ogg", "audio/mpeg", "audio/mp4", "audio/aac",
    "audio/webm", "audio/ogg", "audio/wav", "audio/flac", "image/jpeg", "image/png",
    "image/webp", "image/gif",
}
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": ("default-src 'none'; script-src 'self'; style-src 'self'; "
                                "connect-src 'self'; img-src 'self'; media-src 'self'; "
                                "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
MESSAGES = {
    "UNAUTHORIZED": "请提供有效凭据。", "FORBIDDEN": "当前凭据或来源无权执行此操作。",
    "NOT_FOUND": "没有找到该请求。", "CONFLICT": "任务或设置状态已变化，请刷新后重试。",
    "LOGIN_LOCKED": "登录失败次数已达上限，请在冷却后重试。",
    "LINK_EXPIRED": "下载链接已过期，请重新查询订单。",
    "BODY_TOO_LARGE": "请求正文超过大小上限。", "METHOD": "不支持此请求方式。",
}


def problem(status, code, *, retry=None, message=None):
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else {}
    if retry is not None:
        headers["Retry-After"] = str(retry)
    error = error_view(code, message or MESSAGES.get(code))
    if status == 429:
        error["retryable"] = True
    return JSONResponse({"error": error, "diagnostic": {
        "stage": None, "summary": error["message"], "traceId": None, "details": [],
    }}, status_code=status, headers=headers)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


async def raw_body(request, limit):
    length = request.headers.getlist("content-length")
    if length:
        if len(length) != 1 or not re.fullmatch(r"[0-9]{1,15}", length[0]):
            raise AccessError(422, "PARAMETER")
        if int(length[0]) > limit:
            raise AccessError(413, "BODY_TOO_LARGE")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > limit:
            raise AccessError(413, "BODY_TOO_LARGE")
        raw.extend(chunk)
    if length and len(raw) != int(length[0]):
        raise AccessError(422, "PARAMETER")
    return raw


def invalid_constant(_):
    raise ValueError


async def json_body(request, fields=None, *, optional=False):
    raw = await raw_body(request, 32 * 1024)
    if optional and not raw:
        return {}
    content_type = request.headers.getlist("content-type")
    if len(content_type) != 1 or content_type[0].split(";")[0].strip().lower() != "application/json":
        raise AccessError(415, "PARAMETER")
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=invalid_constant)
        if type(data) is not dict or fields is not None and data.keys() - fields:
            raise ValueError
    except (ValueError, RecursionError):
        raise AccessError(422, "PARAMETER") from None
    return data


def bearer(request, auth):
    headers = request.headers.getlist("authorization")
    if len(headers) == 1:
        scheme, sep, token = headers[0].partition(" ")
        if sep and scheme.lower() == "bearer":
            return auth.verify(token)
    return None


def bot_key(request, auth):
    key = bearer(request, auth)
    if key:
        if key.kind == "bot":
            return key
        raise AccessError(403, "FORBIDDEN")
    if auth.session(request.cookies.get(COOKIE)):
        raise AccessError(403, "FORBIDDEN")
    raise AccessError(401, "UNAUTHORIZED")


def receipt(view, *, submission=False, cancel=False):
    state = view["state"]
    status = 200
    if submission and state in ACTIVE or cancel and state == "cancelling":
        status = 202
    elif submission and state == "rejected":
        status = 422
    elif submission and view["error"] and view["error"]["code"] == "TEMP_FULL":
        status = 503
    elif view["error"] and view["error"]["code"] == "ASSET_EXPIRED":
        status = 410
    headers = {"Location": f"{AUTO}/jobs/{view['jobId']}"} if status == 202 else {}
    return JSONResponse(view, status, headers=headers)


def signed_receipt(engine, base, key, view):
    auth = engine.auto_auth
    order = engine.repo.one("SELECT run_id FROM auto_requests WHERE id=? AND key_id=?", (view["jobId"], key.id))
    if not order:
        raise KeyError(view["jobId"])
    files = engine.automation.files
    records = files.assets(order["run_id"])
    content = {row["id"]: row for row in records if row["role"] == "content"}
    covers = {str(files.asset_path(row, exists=False)): row for row in records if row["role"] == "cover"}

    def link(asset):
        now = auth.clock()
        exp = int(min(now + 600, asset["expires_at"]))
        sig = auth.signature(base, key, view["jobId"], asset["id"], asset["role"], exp)
        query = urlencode({"job": view["jobId"], "exp": exp, "sig": sig})
        return f"{base}{AUTO}/files/{asset['id']}?{query}", instant(exp)

    def cover(item):
        if item.get("coverPath") in covers:
            item["coverUrl"], item["coverExpiresAt"] = link(covers[item["coverPath"]])

    if preview := view["preview"]:
        cover(preview)
        for item in preview["items"]:
            cover(item)
    if result := view["result"]:
        for item in result["assets"]:
            asset = content.get(item["assetId"])
            if asset is None:
                raise MediaError("ASSET_EXPIRED")
            item["downloadUrl"], item["linkExpiresAt"] = link(asset)
            cover(item)
    return view


@contextmanager
def signed_file(engine, base, key, job, asset_id, exp, sig):
    auth = engine.auto_auth
    with engine.repo.lock:
        if not auth.active(key):
            raise AccessError(401, "UNAUTHORIZED")
        row = engine.repo.one("""SELECT a.* FROM auto_requests q JOIN auto_assets a ON a.run_id=q.run_id
            WHERE q.id=? AND q.key_id=? AND a.id=? AND q.state IN ('queued','completed','rejected','failed')""",
                              (job, key.id, asset_id))
        if not row:
            raise KeyError(asset_id)
        expected = auth.signature(base, key, job, asset_id, row["role"], exp)
        if not hmac.compare_digest(sig, expected):
            raise AccessError(403, "FORBIDDEN")
        if row["expires_at"] <= auth.clock() or row["status"] != "ready":
            raise MediaError("ASSET_EXPIRED")
        if exp <= auth.clock():
            raise AccessError(410, "LINK_EXPIRED")
        lease = engine.open_auto_asset(asset_id, job_id=job, key_id=key.id)
        opened = lease.__enter__()
    try:
        yield opened
    finally:
        lease.__exit__(None, None, None)


class FileResponse(StreamingResponse):
    def __init__(self, lease, *args, **kwargs):
        self.lease = lease
        super().__init__(*args, **kwargs)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.lease.__exit__(None, None, None)


def ranged_file(request, lease, valid, *, download=False):
    asset, stream = lease.__enter__()
    streaming = False
    try:
        if not valid():
            raise AccessError(401, "UNAUTHORIZED")
        size = asset["size_bytes"]
        etag = '"' + asset["sha256"] + '"'
        mime = asset["mime"]
        inline = mime in SAFE_INLINE and not download
        disposition = "inline" if inline else "attachment"
        filename = asset["title"]
        if not filename.lower().endswith("." + asset["extension"]):
            filename += "." + asset["extension"]
        headers = {"Accept-Ranges": "bytes", "ETag": etag, "Cache-Control": "no-store",
                   "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(filename, safe='')}",
                   "Content-Type": mime if mime in SAFE_INLINE else "application/octet-stream"}
        start, end, status = 0, size - 1, 200
        ranges = request.headers.getlist("range")
        if ranges and request.headers.get("if-range", etag) == etag:
            try:
                start, end = byte_range(",".join(ranges), size)
            except ValueError:
                return Response(status_code=416, headers=headers | {
                    "Content-Range": f"bytes */{size}", "Content-Length": "0"})
            status = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        headers["Content-Length"] = str(end - start + 1)
        if request.method == "HEAD":
            return Response(status_code=status, headers=headers)

        def chunks():
            remaining = end - start + 1
            stream.seek(start)
            while remaining and valid():
                data = stream.read(min(64 * 1024, remaining))
                if not data:
                    break
                remaining -= len(data)
                if valid():
                    yield data

        response = FileResponse(lease, chunks(), status_code=status, headers=headers)
        streaming = True
        return response
    finally:
        if not streaming:
            lease.__exit__(None, None, None)


def make_app(engine, base_url, mode="loopback", *, network=None, active=lambda: True):
    from .admin import mount_admin

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False)
    auth = engine.auto_auth
    origin = urlsplit(base_url)

    @app.middleware("http")
    async def security(request, call_next):
        peer = request.client.host if request.client else ""
        allowed = (active() and request.headers.getlist("host") == [origin.netloc]
                   and request.url.scheme == origin.scheme
                   and (mode != "loopback" or peer == "127.0.0.1")
                   and (network is None or network.permits(peer)))
        response = await call_next(request) if allowed else problem(403, "FORBIDDEN")
        response.headers.update(SECURITY_HEADERS)
        return response

    @app.exception_handler(AccessError)
    async def access_error(_, exc):
        return problem(exc.status, exc.code, retry=exc.retry)

    @app.exception_handler(MediaError)
    async def media_error(_, exc):
        status = {"RATE_LIMIT": 429, "INTAKE_PAUSED": 503, "TEMP_FULL": 503, "ASSET_EXPIRED": 410,
                  "INVALID_URL": 422, "PARAMETER": 422, "DESTINATION": 503,
                  "DAMAGED": 410, "MEDIA_TOOLS_MISSING": 503}.get(exc.code, 422)
        return problem(status, exc.code, retry=getattr(exc, "retry_after", None))

    @app.exception_handler(Conflict)
    async def conflict(_, __):
        return problem(409, "CONFLICT")

    @app.exception_handler(KeyError)
    async def missing(_, __):
        return problem(404, "NOT_FOUND")

    @app.exception_handler(PermissionError)
    async def unauthorized(_, __):
        return problem(401, "UNAUTHORIZED")

    @app.exception_handler(ValueError)
    async def parameter(_, __):
        return problem(422, "PARAMETER")

    @app.exception_handler(OSError)
    async def operation_failed(_, __):
        return problem(503, "ENGINE")

    @app.exception_handler(FileNotFoundError)
    async def file_missing(_, __):
        return problem(410, "MISSING_FILE")

    @app.exception_handler(HTTPException)
    async def http_error(_, exc):
        return problem(exc.status_code, "METHOD" if exc.status_code == 405 else "NOT_FOUND")

    async def submit(request, action):
        key = bot_key(request, auth)
        idem = request.headers.getlist("idempotency-key")
        if len(idem) > 1 or idem and (action != "deliver" or not uuid_name(idem[0])):
            raise AccessError(422, "PARAMETER")
        body = await json_body(request)

        def submit_and_sign():
            with engine.repo.lock:
                if not auth.active(key):
                    raise PermissionError
                view = getattr(engine, action)(body, key_id=key.id, idempotency_key=idem[0] if idem else None)
                if not auth.active(key):
                    raise PermissionError
                return signed_receipt(engine, base_url, key, view)

        return receipt(await run_in_threadpool(submit_and_sign), submission=True)

    @app.post(AUTO + "/inspect")
    async def inspect(request: Request):
        return await submit(request, "inspect")

    @app.post(AUTO + "/deliver")
    async def deliver(request: Request):
        return await submit(request, "deliver")

    def order(request, job, cancel=False):
        key = bot_key(request, auth)
        if not uuid_name(job):
            raise KeyError(job)
        with engine.repo.lock:
            if not auth.active(key):
                raise PermissionError
            fetch = engine.cancel_auto_job if cancel else engine.get_auto_job
            return receipt(signed_receipt(engine, base_url, key, fetch(job, key_id=key.id)), cancel=cancel)

    @app.get(AUTO + "/jobs/{job}")
    def get(request: Request, job: str):
        return order(request, job)

    @app.post(AUTO + "/jobs/{job}/cancel")
    async def cancel(request: Request, job: str):
        bot_key(request, auth)
        await json_body(request, set())
        return await run_in_threadpool(order, request, job, True)

    def authorize_torrent(key):
        if not auth.active(key):
            raise PermissionError
        guard = engine.get_auto_settings()
        if not guard["allowMagnetIntake"]:
            return problem(403, "FORBIDDEN", message="管理员尚未开放磁力提交权限。")
        engine.automation.rate_torrent_request(key.id, guard)
        return None

    def torrent_title(view):
        return redact_diagnostic(TOKEN.sub("[已隐藏凭证]", view["title"]))[:160]

    @app.post(AUTO + "/torrents")
    async def submit_torrent(request: Request):
        key = bot_key(request, auth)
        # Report the closed guard before touching the body. Check again at admission.
        if not engine.get_auto_settings()["allowMagnetIntake"]:
            return problem(403, "FORBIDDEN", message="管理员尚未开放磁力提交权限。")
        body = await json_body(request, {"magnet"})

        def submit():
            with engine.torrents.state_lock, engine.torrents.lifecycle_lock, engine.repo.lock:
                denied = authorize_torrent(key)
                if denied is not None:
                    return denied
                if not engine.get_auto_settings()["accepting"]:
                    raise MediaError("INTAKE_PAUSED")
                magnet = parse_magnet(body.get("magnet"))
                if not engine.torrent_tools_status()["ready"]:
                    return problem(503, "MEDIA_TOOLS_MISSING", message="请先在桌面启用磁力下载扩展包。")
                view = engine.torrents.add_parsed_magnet(magnet, bot_key=key.id)
                task_id = view["id"]
                return JSONResponse({"taskId": task_id, "state": view["contentState"], "title": torrent_title(view),
                                     "createdAt": instant(view["createdAt"])}, 202,
                                    headers={"Location": f"{AUTO}/torrents/{task_id}"})

        return await run_in_threadpool(submit)

    @app.get(AUTO + "/torrents/{task_id}")
    def get_torrent(request: Request, task_id: str):
        key = bot_key(request, auth)
        with engine.torrents.state_lock, engine.repo.lock:
            denied = authorize_torrent(key)
            if denied is not None:
                return denied
            if not uuid_name(task_id) or not engine.repo.one(
                    "SELECT 1 FROM torrent_bot_owners WHERE task_id=? AND key_id=?", (task_id, key.id)):
                raise KeyError(task_id)
            view = engine.torrents._view(engine.torrents._task(task_id))
            total = view["wantedTotal"]
            progress = min(100, max(0, round(view["wantedDone"] * 100 / total))) if total else 0
            return {"contentState": view["contentState"], "shareState": view["shareState"], "progress": progress,
                    "title": torrent_title(view), "errorMessage": ("磁力任务遇到问题，请在桌面查看详情。"
                                                                  if view["errorCode"] else None)}

    @app.api_route(AUTO + "/files/{asset_id}", methods=["GET", "HEAD"])
    def file(request: Request, asset_id: str):
        key = bot_key(request, auth)
        if not uuid_name(asset_id):
            raise KeyError(asset_id)
        pairs = request.query_params.multi_items()
        query = dict(pairs)
        if (len(pairs) != 3 or query.keys() != {"job", "exp", "sig"}
                or not uuid_name(query["job"]) or not re.fullmatch(r"[0-9]{1,12}", query["exp"])
                or not re.fullmatch(r"[A-Za-z0-9_-]{43}", query["sig"])):
            raise AccessError(403, "FORBIDDEN")
        exp = int(query["exp"])
        lease = signed_file(engine, base_url, key, query["job"], asset_id, exp, query["sig"])
        return ranged_file(request, lease, lambda: active() and auth.active(key) and exp > auth.clock())

    mount_admin(app, engine, base_url, mode, active)
    return app
