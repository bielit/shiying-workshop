"""Acceptance coverage for the four administration panels and their access controls."""
import asyncio
import random
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

import httpx

from desktop.app.automation.admin import ADMIN, STATIC
from desktop.app.automation.api import AUTO, make_app
from desktop.app.automation.auth import AutoAuth
from desktop.app.repository import uid
from desktop.tests.test_auto_api import ApiFixture, BASE, PASSWORD, URL, authorization, source
from shared.engine.runtime_paths import bundled, read_product_version


class Markup(HTMLParser):
    def __init__(self):
        super().__init__()
        self.nav = []
        self.references = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "button" and "data-page" in attrs:
            self.nav.append(attrs["data-page"])
        if tag in ("script", "link", "img"):
            self.references.append(attrs.get("src") or attrs.get("href"))


class WebAdminTests(ApiFixture, unittest.TestCase):
    def login(self, client, *, password=PASSWORD, token="", base=BASE):
        return client.post(ADMIN + "/login", json={"password": password, "adminKey": token}, headers={"Origin": base})

    def write_headers(self, response, base=BASE):
        self.assertEqual(response.status_code, 200, response.text)
        return {"Origin": base, "X-CSRF-Token": response.json()["csrfToken"]}

    def logged_in(self):
        self.engine.auto_auth.rotate_admin(PASSWORD)
        client = self.client()
        return client, self.write_headers(self.login(client))

    def test_static_whitelist_four_sections_and_security_headers(self):
        client = self.client()
        markup = Markup()
        total = 0
        for uri, (name, mime) in STATIC.items():
            if uri == "/admin/":
                continue
            response = client.get(uri)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.headers["content-type"].startswith(mime))
            self.assertEqual(response.headers["referrer-policy"], "no-referrer")
            self.assertEqual(response.headers["x-content-type-options"], "nosniff")
            self.assertIn("script-src 'self'", response.headers["content-security-policy"])
            self.assertIn("frame-ancestors 'none'", response.headers["content-security-policy"])
            self.assertEqual(response.content, (bundled("desktop/app/web_admin") / name).read_bytes())
            total += len(response.content)
            if name == "index.html":
                markup.feed(response.text)
        self.assertEqual(markup.nav, ["overview", "queue", "temp", "settings"])
        self.assertEqual(markup.references, ["/admin/favicon.png", "/admin/admin.css",
                                             "/admin/admin.js", "/admin/logo.png"])
        self.assertLessEqual(total, 100 * 1024)
        for uri in ("/admin/secret.txt", "/admin/index.html", "/admin/../settings.json", "/admin/.git/config"):
            self.assertEqual(client.get(uri).status_code, 404)
        self.assertEqual(client.get(ADMIN + "/overview").status_code, 401)
        self.assertEqual(client.get(ADMIN + "/x-login").status_code, 405)
        self.assertEqual(client.get(ADMIN + "/x-login/export").status_code, 404)

    def test_persistent_lockout_cooldown_origin_csrf_and_session_limits(self):
        self.engine.auto_auth.rotate_admin(PASSWORD)
        client = self.client()
        self.assertEqual(client.post(ADMIN + "/login", json={"password": PASSWORD}).status_code, 403)
        for attempt in range(5):
            result = self.login(client, password="incorrect")
            self.assertEqual(result.status_code, 429 if attempt == 4 else 401)
        self.assertEqual(result.headers["Retry-After"], "300")
        self.engine.auto_auth = AutoAuth(self.engine.repo, lambda: self.now)
        client = self.client()
        self.now += 299
        locked = self.login(client)
        self.assertEqual((locked.status_code, locked.headers["Retry-After"]), (429, "1"))
        bot = authorization(self.engine.auto_auth.issue("登录锁无关机器人")["token"])
        self.assertEqual(client.post(AUTO + "/inspect", json=source(), headers=bot).status_code, 202)
        self.now += 1
        success = self.login(client)
        headers = self.write_headers(success)
        self.assertIn("HttpOnly", success.headers["Set-Cookie"])
        self.assertIn("SameSite=strict", success.headers["Set-Cookie"])
        self.assertNotIn("Secure", success.headers["Set-Cookie"])
        self.assertEqual(client.patch(ADMIN + "/intake", json={"accepting": False}).status_code, 403)
        self.assertEqual(client.patch(ADMIN + "/intake", json={"accepting": False},
                                      headers=headers | {"Origin": "https://different.invalid"}).status_code, 403)
        self.assertEqual(client.patch(ADMIN + "/intake", json={"accepting": False},
                                      headers=headers | {"X-CSRF-Token": "invalid"}).status_code, 403)
        self.assertEqual(client.get(ADMIN + "/overview").status_code, 200)
        self.now += 1800
        self.assertEqual(client.get(ADMIN + "/overview").status_code, 401)
        self.assertEqual(self.login(client).status_code, 200)
        for _ in range(16):
            self.now += 1799
            self.assertEqual(client.get(ADMIN + "/session").status_code, 200)
        self.now += 16
        self.assertEqual(client.get(ADMIN + "/session").status_code, 401)
        logged_in = self.write_headers(self.login(client))
        self.assertEqual(client.post(ADMIN + "/logout", headers=logged_in).status_code, 204)
        self.assertEqual(client.get(ADMIN + "/session").status_code, 401)

    def test_public_login_requires_both_and_rotation_invalidates_sessions(self):
        old = self.engine.auto_auth.rotate_admin(PASSWORD, True)["token"]
        base = "https://engine.example.invalid"
        client = self.client(base=base, mode="public", peer="203.0.113.5")
        self.assertEqual(self.login(client, base=base).status_code, 401)
        self.assertEqual(self.login(client, password="", token=old, base=base).status_code, 401)
        logged = self.login(client, token=old, base=base)
        headers = self.write_headers(logged, base)
        self.assertIn("Secure", logged.headers["set-cookie"])
        self.assertEqual(client.get(ADMIN + "/settings").status_code, 200)
        rotated = client.post(ADMIN + "/admin-credential/rotate", json={"rotateKey": True}, headers=headers)
        new = rotated.json()["token"]
        self.assertNotEqual(new, old)
        self.assertEqual(client.get(ADMIN + "/settings").status_code, 401)
        self.assertEqual(client.get(ADMIN + "/settings", headers=authorization(old)).status_code, 401)
        self.assertEqual(self.login(client, token=new, base=base).status_code, 200)
        self.assertEqual(client.get(ADMIN + "/settings", headers=authorization(new)).status_code, 200)

    def test_bot_key_lifecycle_and_immediate_download_revocation(self):
        admin, write = self.logged_in()
        bot = self.client()
        issued = admin.post(ADMIN + "/keys", json={"note": "<b>同步机器人</b>"}, headers=write)
        self.assertEqual(issued.status_code, 201, issued.text)
        original = issued.json()
        key_path = ADMIN + "/keys/" + original["id"]
        old = authorization(original["token"])
        order = self.deliver(bot, old)
        link = order["result"]["assets"][0]["downloadUrl"]
        self.assertEqual(bot.head(link, headers=old).status_code, 200)
        listed = admin.get(ADMIN + "/keys")
        row, = listed.json()["keys"]
        self.assertEqual((row["note"], row["mask"]), ("<b>同步机器人</b>", "••••" + original["token"][-4:]))
        self.assertNotIn(original["token"], listed.text)
        self.assertNotIn("token", row)
        self.assertNotIn("digest", row)

        rotated = admin.post(key_path + "/rotate", json={}, headers=write)
        self.assertEqual(rotated.status_code, 200, rotated.text)
        replacement = authorization(rotated.json()["token"])
        self.assertNotEqual(old, replacement)
        self.assertEqual(bot.head(link, headers=old).status_code, 401)
        self.assertEqual(bot.get(link, headers=replacement).status_code, 403)
        view = bot.get(AUTO + "/jobs/" + order["jobId"], headers=replacement)
        new_link = view.json()["result"]["assets"][0]["downloadUrl"]
        self.assertEqual(bot.head(new_link, headers=replacement).status_code, 200)
        revoked = admin.delete(key_path, headers=write)
        self.assertTrue(revoked.json()["revoked"])
        self.assertIsNotNone(revoked.json()["revokedAt"])
        self.assertEqual(bot.get(new_link, headers=replacement | {"Range": "bytes=0-0"}).status_code, 401)
        self.assertEqual(admin.post(key_path + "/rotate", json={}, headers=write).status_code, 409)

    def test_revoking_a_key_interrupts_an_existing_stream_and_releases_lease(self):
        admin, write = self.logged_in()
        issued = admin.post(ADMIN + "/keys", json={"note": "流式吊销"}, headers=write).json()
        key = authorization(issued["token"])
        self.worker.size = 200_000
        bot = self.client()
        asset = self.deliver(bot, key)["result"]["assets"][0]
        app = make_app(self.engine, BASE)
        chunks = []

        async def watch(scope, receive, send):
            async def observe(message):
                if message["type"] == "http.response.body" and message.get("body"):
                    chunks.append(len(message["body"]))
                    if len(chunks) == 1:
                        self.engine.change_auto_key(issued["id"], False)
                await send(message)
            await app(scope, receive, observe)

        async def fetch():
            transport = httpx.ASGITransport(app=watch)
            async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
                return await client.get(asset["downloadUrl"], headers=key)

        result = asyncio.run(fetch())
        self.assertEqual(result.status_code, 200)
        self.assertEqual(chunks, [65536])
        self.assertEqual(self.engine.automation.files.leases, {})

    def test_overview_intake_trial_queue_and_redacted_diagnostic(self):
        admin, write = self.logged_in()
        bot = authorization(self.engine.auto_auth.issue("试跑对照")["token"])
        self.assertEqual(admin.get(ADMIN + "/overview").json()["version"], read_product_version()["version"])
        self.assertFalse(admin.patch(ADMIN + "/intake", json={"accepting": False}, headers=write).json()["accepting"])
        self.assertEqual(admin.post(AUTO + "/inspect", json=source(), headers=bot).status_code, 503)
        self.assertTrue(admin.patch(ADMIN + "/intake", json={"accepting": True}, headers=write).json()["accepting"])
        self.assertEqual(admin.post(ADMIN + "/trials", json=source() | {"action": "inspect", "remote": False},
                                    headers=write).status_code, 422)
        trial = admin.post(ADMIN + "/trials", json=source() | {"action": "inspect"}, headers=write)
        self.assertEqual(trial.status_code, 200, trial.text)
        job = trial.json()["jobId"]
        self.assertEqual(admin.get(AUTO + "/jobs/" + job, headers=bot).status_code, 404)
        self.assertEqual(admin.get(ADMIN + "/overview").json()["queued"], 1)
        self.assertEqual(admin.delete(ADMIN + "/queue/" + job, headers=write).status_code, 409)
        self.assertEqual(admin.post(ADMIN + "/queue/" + job + "/cancel", json={}, headers=write).status_code, 204)
        self.assertEqual(admin.get(ADMIN + "/queue").json()["jobs"][0]["state"], "cancelled")
        self.assertEqual(admin.delete(ADMIN + "/queue/" + job, headers=write).status_code, 204)
        self.assertEqual(self.engine.get_auto_job(job)["state"], "cancelled")
        sensitive = ("Cookie: secret-cookie", "https://nick:proxy-password@proxy.invalid/a?sig=xyz",
                     "Bearer secret-token", str(self.root / "private.txt"))
        desktop, = self.engine.repo.submit([("file", "descriptor", URL)], {})["sourceIds"]
        row = next(row for row in self.engine.repo.snapshot() if row["source"] == desktop)
        self.engine.repo.change(row["id"], 0, state="failed", details={
            "errorCode": "NETWORK", "errorMessage": sensitive[0], "debug": {"trace": list(sensitive), "hasCookies": True},
        })
        view = admin.get(ADMIN + "/queue")
        item, = view.json()["jobs"]
        self.assertEqual(item["kind"], "desktop")
        self.assertEqual(item["diagnostic"]["details"], ["错误代码 NETWORK"])
        for value in (*sensitive, "proxy-password", "xyz", "hasCookies", "secret-token"):
            self.assertNotIn(value, view.text)

    def test_temp_preview_clear_and_guard_conflict_with_private_client(self):
        admin, write = self.logged_in()
        headers = authorization(self.engine.auto_auth.issue("音频试播")["token"])
        worker_run = self.worker.run

        def audio_file(*args):
            kind, event = worker_run(*args)
            if args[2]["operation"] == "download_file":
                event["result"]["filename"] = "试听.mp3"
            return kind, event

        with patch.object(self.worker, "run", side_effect=audio_file):
            view = self.deliver(admin, headers)
        data = admin.get(ADMIN + "/temp").json()
        asset, = data["assets"]
        self.assertTrue(asset["previewable"])
        self.assertEqual((data["count"], data["sizeBytes"]), (1, 12))
        media = admin.get(asset["contentUrl"], headers={"Range": "bytes=1-2"})
        self.assertEqual((media.status_code, media.headers["content-type"], len(media.content)), (206, "audio/mpeg", 2))
        self.assertEqual(admin.head(asset["contentUrl"]).status_code, 200)
        self.assertTrue(admin.get(asset["contentUrl"] + "?download=1").headers["content-disposition"].startswith("attachment"))
        self.assertEqual(self.client().get(asset["contentUrl"], headers=headers).status_code, 403)
        self.assertEqual(admin.delete(ADMIN + "/queue/" + view["jobId"], headers=write).status_code, 204)
        self.assertEqual(admin.get(asset["contentUrl"]).status_code, 200)
        guard = admin.get(ADMIN + "/settings").json()["guardrails"]
        self.engine.execute("auto_settings_update", [{"maxSizeMb": 45}, guard["settingsRevision"]])
        stale = admin.patch(ADMIN + "/settings", json={"maxSizeMb": 44, "settingsRevision": guard["settingsRevision"]}, headers=write)
        self.assertEqual(stale.status_code, 409)
        applied = admin.patch(ADMIN + "/settings",
                              json={"maxSizeMb": 44, "settingsRevision": guard["settingsRevision"] + 1}, headers=write)
        self.assertEqual(applied.json()["guardrails"]["maxSizeMb"], 44)
        self.assertEqual(self.engine.execute("auto_settings", [])["maxSizeMb"], 44)
        self.assertEqual(admin.delete(ADMIN + "/temp/" + uid(), headers=write).status_code, 404)
        self.assertEqual(admin.request("DELETE", ADMIN + "/temp", json={"count": 2, "sizeBytes": 12}, headers=write).status_code, 409)
        lease = self.engine.open_auto_asset(asset["assetId"])
        _, _stream = lease.__enter__()
        try:
            cleanup = admin.request("DELETE", ADMIN + "/temp", json={"count": 1, "sizeBytes": 12}, headers=write)
            self.assertEqual(cleanup.json(), {"deleted": 0, "pending": 1})
        finally:
            lease.__exit__(None, None, None)
        self.assertEqual(admin.get(ADMIN + "/temp").json()["count"], 0)
        self.assertFalse(Path(view["result"]["assets"][0]["localPath"]).exists())

    def test_24_proxy_forms_match_desktop_normalization(self):
        admin, write = self.logged_in()
        rng = random.Random(43584)
        user, password = "test@name", "test/#?密"
        for index in range(24):
            scheme = rng.choice(("", "http://", "https://", "socks5h://"))
            host = rng.choice(("proxy.example.invalid", "127.0.0.1", "[::1]"))
            authority = f"{host}:{rng.choice((80, 443, 1080, 8080))}"
            address = scheme + authority + "/" * rng.randrange(4)
            combined = (scheme or "http://") + quote(user, safe="") + ":" + quote(password, safe="") + "@" + authority
            with self.subTest(index=index):
                res = admin.put(ADMIN + "/proxy", json={"mode": "manual", "address": address,
                                                        "username": user, "password": password}, headers=write)
                self.assertEqual(res.status_code, 204, res.text)
                self.assertEqual(self.secret.read("proxy.dpapi"), combined)
                display = self.engine.settings.get("proxyAddress")
                self.engine.set_proxy("manual", combined + "/")
                self.assertEqual(self.secret.read("proxy.dpapi"), combined)
                self.assertEqual(self.engine.settings.get("proxyAddress"), display)
                bad = address.rstrip("/") + rng.choice(("/?a=b", "#", "/path", "\\", "%0a"))
                rejected = admin.put(ADMIN + "/proxy", json={"mode": "manual", "address": bad,
                                                             "username": user, "password": password}, headers=write)
                self.assertEqual(rejected.status_code, 422)
                self.assertEqual(self.secret.read("proxy.dpapi"), combined)

    def test_proxy_and_x_credentials_are_write_only(self):
        admin, write = self.logged_in()
        proxy = "http://user:unique-pass@proxy.example.invalid:8080"
        res = admin.put(ADMIN + "/proxy", json={"mode": "manual", "address": proxy}, headers=write)
        self.assertEqual(res.status_code, 204)
        self.assertEqual(self.secret.read("proxy.dpapi"), proxy)
        self.assertNotIn("unique-pass", admin.get(ADMIN + "/settings").text)
        mock_result = {"successes": 3, "medianMs": 55, "statuses": [200, 200, 200], "handshake": True, "message": "已连接"}
        with patch("desktop.app.service.Transport") as transport:
            transport.return_value.test_connection.return_value = mock_result
            speed = admin.post(ADMIN + "/proxy/test", json={}, headers=write)
            self.assertEqual(speed.json(), mock_result)
            transport.assert_called_once_with("manual", proxy, remote=True, allow_fake_ip=True)
            transport.return_value.test_connection.assert_called_once_with()
            self.assertEqual(admin.post(ADMIN + "/proxy/test", json={"url": URL}, headers=write).status_code, 422)
        text = ("# Netscape HTTP Cookie File\n.x.com\tTRUE\t/\tTRUE\t0\tauth_token\tunique-x-cookie\n"
                ".example.invalid\tTRUE\t/\tTRUE\t0\tother\tforeign-cookie\n")
        upload = write | {"Content-Type": "text/plain"}
        self.assertEqual(admin.put(ADMIN + "/x-login", content=text, headers=upload).status_code, 200)
        state = admin.get(ADMIN + "/x-login/status")
        self.assertEqual(state.json()["domains"], {"x.com": 1})
        self.assertEqual(state.json()["count"], 1)
        self.assertNotIn("unique-x-cookie", state.text)
        self.assertNotIn("foreign-cookie", self.secret.read("cookies.dpapi"))
        epoch = self.engine.automation.credential_epoch()
        invalid = admin.put(ADMIN + "/x-login", content="bad", headers=upload)
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(self.engine.automation.credential_epoch(), epoch)
        self.assertEqual(admin.get(ADMIN + "/x-login/status").json()["count"], 1)
        self.assertEqual(admin.delete(ADMIN + "/x-login", headers=write).json()["count"], 0)
        self.assertEqual(self.engine.automation.credential_epoch(), epoch + 1)
