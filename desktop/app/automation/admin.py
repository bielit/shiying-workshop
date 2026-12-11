"""Same-origin administration routes and bundled browser resources."""
import hmac

from fastapi import Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from shared.engine.runtime_paths import bundled

from ..repository import Conflict
from .api import SAFE_INLINE, bearer, json_body, ranged_file, raw_body
from .auth import COOKIE, AccessError
from .rules import DEFAULTS
from .store import uuid_name

ADMIN = "/api/admin/v1"
PREVIEW = frozenset(mime for mime in SAFE_INLINE if mime.startswith(("audio/", "video/")))
STATIC = {
    "/admin": ("index.html", "text/html"),
    "/admin/": ("index.html", "text/html"),
    "/admin/admin.css": ("admin.css", "text/css"),
    "/admin/admin.js": ("admin.js", "text/javascript"),
    "/admin/logo.png": ("logo.png", "image/png"),
    "/admin/favicon.png": ("favicon.png", "image/png"),
}


def mount_admin(app, engine, base, mode, active):
    auth = engine.auto_auth
    secure = base.startswith("https://")

    def same_origin(request):
        if request.headers.getlist("origin") != [base]:
            raise AccessError(403, "FORBIDDEN")

    def admin(request, *, write=False):
        key = bearer(request, auth)
        sid = request.cookies.get(COOKIE)
        if key and key.kind != "admin":
            raise AccessError(403, "FORBIDDEN")
        csrf = auth.key_csrf(key) if key else (
            auth.session(sid) if "authorization" not in request.headers else None)
        if not csrf:
            raise AccessError(401, "UNAUTHORIZED")
        if write:
            same_origin(request)
            values = request.headers.getlist("x-csrf-token")
            if len(values) != 1 or not hmac.compare_digest(values[0].encode("latin-1"), csrf.encode("ascii")):
                raise AccessError(403, "FORBIDDEN")
        return key, sid, csrf

    def identifier(value):
        if not uuid_name(value):
            raise KeyError(value)
        return value

    async def resource(request: Request):
        file, mime = STATIC[request.url.path]
        raw = (bundled("desktop/app/web_admin") / file).read_bytes()
        return Response(raw, media_type=mime)

    for path in STATIC:
        app.add_api_route(path, resource, methods=["GET"], include_in_schema=False)

    @app.get(ADMIN + "/session")
    def session(request: Request):
        _, _, csrf = admin(request)
        return {"csrfToken": csrf, "version": engine.product["version"]}

    @app.post(ADMIN + "/login")
    async def login(request: Request):
        key = bearer(request, auth)
        if key and key.kind == "bot":
            raise AccessError(403, "FORBIDDEN")
        same_origin(request)
        data = await json_body(request, {"password", "adminKey"})
        password, token = data.get("password", ""), data.get("adminKey", "")
        if not isinstance(password, str) or not isinstance(token, str) or len(password) > 256 or len(token) > 128:
            raise AccessError(422, "PARAMETER")
        peer = request.client.host if request.client else ""
        sid, csrf = await run_in_threadpool(auth.login, peer, mode, password, token)
        auth.logout(request.cookies.get(COOKIE))
        response = JSONResponse({"csrfToken": csrf, "version": engine.product["version"]})
        response.set_cookie(COOKIE, sid, max_age=28800, path="/api/admin/v1", httponly=True,
                            samesite="strict", secure=secure)
        return response

    @app.post(ADMIN + "/logout")
    async def logout(request: Request):
        _, sid, _ = admin(request, write=True)
        await json_body(request, set(), optional=True)
        auth.logout(sid)
        response = Response(status_code=204)
        response.delete_cookie(COOKIE, path="/api/admin/v1", httponly=True, samesite="strict", secure=secure)
        return response

    @app.get(ADMIN + "/overview")
    def overview(request: Request):
        admin(request)
        return engine.auto_overview() | torrent_status()

    @app.patch(ADMIN + "/intake")
    async def intake(request: Request):
        admin(request, write=True)
        data = await json_body(request, {"accepting"})
        if type(data.get("accepting")) is not bool:
            raise AccessError(422, "PARAMETER")
        return await run_in_threadpool(engine.set_auto_intake, data["accepting"])

    @app.post(ADMIN + "/trials")
    async def trial(request: Request):
        admin(request, write=True)
        data = await json_body(request)
        action = data.pop("action", None)
        if action not in ("inspect", "deliver"):
            raise AccessError(422, "PARAMETER")
        return await run_in_threadpool(engine.auto_trial, action, data)

    @app.get(ADMIN + "/queue")
    def queue(request: Request):
        admin(request)
        return {"jobs": engine.auto_queue()}

    @app.post(ADMIN + "/queue/{job_id}/cancel")
    async def cancel(request: Request, job_id: str):
        admin(request, write=True)
        await json_body(request, set(), optional=True)
        await run_in_threadpool(engine.admin_queue_action, identifier(job_id))
        return Response(status_code=204)

    @app.delete(ADMIN + "/queue/{job_id}")
    def remove(request: Request, job_id: str):
        admin(request, write=True)
        engine.admin_queue_action(identifier(job_id), True)
        return Response(status_code=204)

    def temp_view():
        keys = ("assetId", "role", "title", "extension", "mime", "sizeBytes", "durationSeconds",
                "reuseCount", "assetExpiresAt")
        assets = [{key: row[key] for key in keys} | {
            "contentUrl": f"{ADMIN}/temp/{row['assetId']}/content", "previewable": row["mime"] in PREVIEW
        } for row in engine.list_auto_assets(verify_digest=False)]
        return {"assets": assets, "count": len(assets), "sizeBytes": sum(row["sizeBytes"] for row in assets)}

    @app.get(ADMIN + "/temp")
    def temp(request: Request):
        admin(request)
        return temp_view()

    @app.api_route(ADMIN + "/temp/{asset_id}/content", methods=["GET", "HEAD"])
    def content(request: Request, asset_id: str):
        key, sid, _ = admin(request)
        query = request.query_params.multi_items()
        if query and query != [("download", "1")]:
            raise AccessError(422, "PARAMETER")
        lease = engine.open_auto_asset(identifier(asset_id))
        return ranged_file(request, lease, lambda: active() and bool(auth.active(key) if key else auth.session(sid)),
                           download=bool(query))

    @app.delete(ADMIN + "/temp/{asset_id}")
    def clear_one(request: Request, asset_id: str):
        admin(request, write=True)
        with engine.repo.lock:
            if not engine.repo.one("SELECT 1 FROM auto_assets WHERE id=? AND status='ready'", (identifier(asset_id),)):
                raise KeyError(asset_id)
            return engine.delete_auto_asset(asset_id)

    @app.delete(ADMIN + "/temp")
    async def clear(request: Request):
        admin(request, write=True)
        data = await json_body(request, {"count", "sizeBytes"}, optional=True)

        def delete():
            with engine.repo.lock:
                if data:
                    if data.keys() != {"count", "sizeBytes"} or any(type(value) is not int for value in data.values()):
                        raise ValueError
                    view = temp_view()
                    if any(value != view[key] for key, value in data.items()):
                        raise Conflict("临时区内容已变化，请重新确认。")
                return engine.clear_auto_assets()

        return await run_in_threadpool(delete)

    def torrent_status():
        state = engine.torrent_tools_status()
        return {"torrentTools": {key: state[key] for key in ("ready", "installing", "bundledAvailable")},
                "torrentActiveCount": engine.torrents.active_total()}

    def settings_view():
        with engine.settings.lock:
            guard = engine.get_auto_settings()
            proxy = {"mode": engine.settings.get("proxyMode"), "address": engine.settings.get("proxyAddress")}
        # Older configurations may have kept user information in the display address.
        if "@" in proxy["address"]:
            proxy["address"] = ""
        return {"guardrails": guard, "listener": engine.auto_http_status(),
                "credentials": auth.credentials(), "proxy": proxy,
                "version": engine.product["version"], "mediaTools": engine.media_status()} | torrent_status()

    @app.get(ADMIN + "/settings")
    def settings(request: Request):
        admin(request)
        return settings_view()

    @app.patch(ADMIN + "/settings")
    async def save_settings(request: Request):
        admin(request, write=True)
        data = await json_body(request, DEFAULTS.keys() | {"settingsRevision"})
        revision = data.pop("settingsRevision", None)
        if type(revision) is not int or revision < 0 or not data:
            raise AccessError(422, "PARAMETER")
        await run_in_threadpool(engine.update_auto_settings, data, revision)
        return await run_in_threadpool(settings_view)

    @app.post(ADMIN + "/admin-credential/rotate")
    async def rotate_admin(request: Request):
        admin(request, write=True)
        data = await json_body(request, {"password", "rotateKey"})
        if "password" in data and not isinstance(data["password"], str):
            raise AccessError(422, "PARAMETER")
        return await run_in_threadpool(auth.rotate_admin, data.get("password"), data.get("rotateKey", False))

    @app.get(ADMIN + "/keys")
    def keys(request: Request):
        admin(request)
        return {"keys": auth.list_keys()}

    @app.post(ADMIN + "/keys", status_code=201)
    async def issue(request: Request):
        admin(request, write=True)
        data = await json_body(request, {"note"})
        return await run_in_threadpool(auth.issue, data.get("note"))

    @app.post(ADMIN + "/keys/{key_id}/rotate")
    async def rotate(request: Request, key_id: str):
        admin(request, write=True)
        await json_body(request, set(), optional=True)
        return await run_in_threadpool(engine.change_auto_key, identifier(key_id), True)

    @app.delete(ADMIN + "/keys/{key_id}")
    def revoke(request: Request, key_id: str):
        admin(request, write=True)
        return engine.change_auto_key(identifier(key_id), False)

    @app.put(ADMIN + "/proxy")
    async def proxy(request: Request):
        admin(request, write=True)
        data = await json_body(request, {"mode", "address", "username", "password"})
        await run_in_threadpool(engine.set_proxy, data.get("mode"), data.get("address", ""),
                                data.get("username"), data.get("password"))
        return Response(status_code=204)

    @app.post(ADMIN + "/proxy/test")
    async def test_proxy(request: Request):
        admin(request, write=True)
        await json_body(request, set(), optional=True)
        return await run_in_threadpool(engine.auto_proxy_test)

    @app.get(ADMIN + "/x-login/status")
    def x_status(request: Request):
        admin(request)
        return engine.auto_cookie_status()

    @app.put(ADMIN + "/x-login")
    async def upload(request: Request):
        admin(request, write=True)
        if request.headers.get("content-type", "").split(";")[0].lower().strip() != "text/plain":
            raise AccessError(415, "PARAMETER")
        data = await raw_body(request, 5 * 1024 * 1024)
        await run_in_threadpool(engine.import_cookies, data.decode("utf-8-sig"))
        return await run_in_threadpool(engine.auto_cookie_status)

    @app.delete(ADMIN + "/x-login")
    def clear_x(request: Request):
        admin(request, write=True)
        engine.clear_cookies()
        return engine.auto_cookie_status()
