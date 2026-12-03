"""Exercise the robot HTTP contract through its real ASGI routes."""
import hashlib
import http.client
import io
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient

from desktop.app.automation.api import AUTO, make_app
from desktop.app.automation.auth import SCRYPT
from desktop.app.config import prepare_data
from desktop.app.daemon import AutoListener, ControlServer, initialize_admin
from desktop.app.engine_client import EngineClient
from desktop.app.lan.server import Network
from desktop.app.main import main
from desktop.app.platform_runtime import EngineLock
from desktop.app.repository import Repository
from desktop.app.service import EngineService
from desktop.tests.test_auto_media import JPG, PUBLIC, WorkerBridge
from desktop.tests.test_auto_store import FileWorker, MemorySecrets

BASE = "http://127.0.0.1:8766"
PASSWORD = "Glacier Map / Teal-74"
URL = "https://example.invalid/object.bin"


def authorization(key):
    return {"Authorization": "Bearer " + key}


def source(url=URL, wait=0):
    return {"url": url, "sourceType": "file", "waitSeconds": wait}


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class ApiFixture:
    def setUp(self):
        self.now = 1_800_000_000.0
        self.secret = MemorySecrets()
        self.worker = FileWorker()
        self.root = self.temp_root()
        prepare_data(self.root)
        self.engine = self.new_engine(self.root)
        self.addCleanup(self.engine.close)

    def temp_root(self):
        base = Path(os.environ.get("SHIYING_DATA_DIR") or tempfile.gettempdir())
        base.mkdir(parents=True, exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=base, ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        return Path(temp.name)

    def new_engine(self, root):
        return EngineService(root, secrets=(self.secret, lambda data, **kw: data), host=self.worker,
                             autostart=False, clock=lambda: self.now)

    def client(self, *, base=BASE, mode="loopback", peer="127.0.0.1", app=None):
        client = TestClient(app or make_app(self.engine, base, mode), base_url=base, client=(peer, 1832))
        self.addCleanup(client.close)
        return client

    def dispatch(self, client, order, headers, state="completed"):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.engine.scheduler.dispatch()
            response = client.get(AUTO + "/jobs/" + order, headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            view = response.json()
            if view["state"] == state:
                return view
            if view["state"] in {"completed", "failed", "rejected", "cancelled"}:
                self.fail(view)
            time.sleep(.02)
        self.fail("订单未进入预期状态")

    def deliver(self, client, headers, url=URL):
        response = client.post(AUTO + "/deliver", json=source(url), headers=headers)
        self.assertEqual(response.status_code, 202, response.text)
        return self.dispatch(client, response.json()["jobId"], headers)


class AutoApiTests(ApiFixture, unittest.TestCase):
    def test_permissions_and_strict_request(self):
        client = self.client()
        first = authorization(self.engine.auto_auth.issue("甲")["token"])
        second = authorization(self.engine.auto_auth.issue("乙")["token"])
        admin = authorization(self.engine.auto_auth.rotate_admin(rotate_key=True)["token"])
        self.assertEqual(client.post(AUTO + "/inspect", json=source()).status_code, 401)
        self.assertEqual(client.post(AUTO + "/inspect", json=source(), headers=admin).status_code, 403)
        for path in ("/overview", "/settings", "/keys", "/x-login/status", "/queue", "/temp"):
            self.assertEqual(client.get("/api/admin/v1" + path, headers=first).status_code, 403, path)
        for path in ("/api/v1/assets", "/api/lan/v1/assets", "/internal/v1/sync", "/openapi.json", AUTO + "/assets"):
            self.assertEqual(client.get(path, headers=first).status_code, 404, path)
        for field in ("input", "destination", "workDir", "ffmpeg", "cookieText", "proxy", "remote", "allowFakeIp"):
            with self.subTest(field=field):
                self.assertEqual(client.post(AUTO + "/deliver", json=source() | {field: "x"}, headers=first).status_code, 422)
        for entry in ({"waitSeconds": True}, {"sourceType": ["file"]}, {"callerId": ""}, {"maxSizeMb": "20"},
                      {"presetId": "mp4_chat"}, {"url": "file:///tmp/test"}, {"mediaId": "1"}):
            self.assertEqual(client.post(AUTO + "/deliver", json=source() | entry, headers=first).status_code, 422, entry)
        self.assertEqual(client.post(AUTO + "/inspect", content=b"x" * 32769, headers=first).status_code, 413)
        json_headers = first | {"Content-Type": "application/json"}
        self.assertEqual(client.post(AUTO + "/inspect", content=b'{"url":"x","url":"y"}', headers=json_headers).status_code, 422)
        self.assertEqual(client.post(AUTO + "/inspect", content=b'{"waitSeconds":NaN}', headers=json_headers).status_code, 422)
        submission = client.post(AUTO + "/inspect", json=source(), headers=first)
        self.assertEqual(submission.status_code, 202, submission.text)
        path = submission.headers["Location"]
        unknown = client.get(AUTO + "/jobs/" + str(uuid4()), headers=second)
        other = client.get(path, headers=second)
        self.assertEqual((other.status_code, other.json()), (404, unknown.json()))
        self.assertEqual(client.post(path + "/cancel", json={}, headers=second).status_code, 404)
        self.assertEqual(client.post(path + "/cancel", json={"extra": True}, headers=first).status_code, 422)
        self.assertEqual(client.post(path + "/cancel", json={}, headers=first).json()["state"], "cancelled")
        self.assertEqual(client.post(path + "/cancel", json={}, headers=first).status_code, 200)
        self.assertEqual(client.get(path, headers=first | {"Host": "other.invalid"}).status_code, 403)
        outside = self.client(peer="192.168.1.8")
        self.assertEqual(outside.get(path, headers=first | {"X-Forwarded-For": "127.0.0.1"}).status_code, 403)

    def test_inspect_deliver_lookup_idempotency_and_range(self):
        client = self.client()
        first = authorization(self.engine.auto_auth.issue("机器人一")["token"])
        second = authorization(self.engine.auto_auth.issue("机器人二")["token"])
        inspected = client.post(AUTO + "/inspect", json=source(), headers=first)
        self.assertEqual(inspected.status_code, 202)
        preview = self.dispatch(client, inspected.json()["jobId"], first)
        self.assertEqual(preview["preview"]["file"]["sizeBytes"], 12)
        self.assertIsNone(preview["preview"]["durationSeconds"])
        self.assertIsNone(preview["result"])
        self.assertEqual(client.post(AUTO + "/inspect", json=source(wait=1), headers=second).status_code, 200)
        idem = {"Idempotency-Key": str(uuid4())}
        submitted = client.post(AUTO + "/deliver", json=source(), headers=first | idem)
        self.assertEqual(submitted.status_code, 202, submitted.text)
        job = submitted.json()["jobId"]
        result = self.dispatch(client, job, first)["result"]["assets"][0]
        data = Path(result["localPath"]).read_bytes()
        self.assertEqual(hashlib.sha256(data).hexdigest(), result["sha256"])
        self.assertTrue(result["downloadUrl"].startswith(BASE + AUTO + "/files/"))
        replay = client.post(AUTO + "/deliver", json=source(wait=3), headers=first | idem)
        self.assertEqual((replay.status_code, replay.json()["jobId"]), (200, job))
        different = client.post(AUTO + "/deliver", json=source(URL + "?source=2"), headers=first | idem)
        self.assertEqual(different.status_code, 409)
        self.assertEqual(client.post(f"{AUTO}/jobs/{job}/cancel", json={}, headers=first).status_code, 409)

        link = result["downloadUrl"]
        head = client.head(link, headers=first)
        self.assertEqual((head.status_code, head.content, head.headers["Content-Length"]), (200, b"", str(len(data))))
        self.assertEqual(head.headers["Cache-Control"], "no-store")
        self.assertEqual(head.headers["ETag"], '"' + result["sha256"] + '"')
        part = client.get(link, headers=first | {"Range": "bytes=2-5", "If-Range": head.headers["ETag"]})
        self.assertEqual((part.status_code, part.content, part.headers["Content-Range"]), (206, data[2:6], "bytes 2-5/12"))
        self.assertEqual(client.head(link, headers=first | {"Range": "bytes=-2"}).headers["Content-Length"], "2")
        whole = client.get(link, headers=first | {"Range": "bytes=0-0", "If-Range": '"stale"'})
        self.assertEqual((whole.status_code, whole.content), (200, data))
        for value in ("bytes=24-", "bytes=0-1,4-5", "bytes=-0"):
            res = client.get(link, headers=first | {"Range": value})
            self.assertEqual((res.status_code, res.headers["Content-Range"]), (416, "bytes */12"))
        self.assertEqual(client.get(link).status_code, 401)
        self.assertEqual(client.get(link, headers=second).status_code, 404)
        reused = client.post(AUTO + "/deliver", json=source(), headers=second)
        self.assertEqual(reused.status_code, 200)
        self.assertTrue(reused.json()["reused"])
        reused_id = reused.json()["jobId"]
        reused_asset = reused.json()["result"]["assets"][0]
        self.assertEqual(reused_asset["assetId"], result["assetId"])
        self.assertEqual(client.get(reused_asset["downloadUrl"], headers=second).content, data)
        parsed = urlsplit(link)
        params = {key: values[0] for key, values in parse_qs(parsed.query).items()}
        foreign = parsed.path + "?" + urlencode(params | {"job": reused_id})
        self.assertEqual(client.get(foreign, headers=second).status_code, 403)
        self.assertEqual(client.get(parsed.path + "?" + urlencode(params | {"sig": "0" * 43}), headers=first).status_code, 403)
        self.assertEqual(int(params["exp"]), self.now + 600)
        self.now += 600
        self.assertEqual(client.head(link, headers=first).status_code, 410)
        refreshed = client.get(f"{AUTO}/jobs/{job}", headers=first).json()["result"]["assets"][0]
        changed = Path(refreshed["localPath"])
        changed.write_bytes(b"x" * len(data))
        self.assertEqual(client.get(refreshed["downloadUrl"], headers=first).status_code, 410)
        self.now += 3000
        expired = client.get(f"{AUTO}/jobs/{job}", headers=first)
        self.assertEqual((expired.status_code, expired.json()["error"]["code"]), (410, "ASSET_EXPIRED"))

    def test_running_cancel_rate_limit_and_short_asset_expiry(self):
        client = self.client()
        bot = authorization(self.engine.auto_auth.issue("限流")["token"])
        self.engine.update_auto_settings({"ttlMinutes": 1, "callerPerMinute": 2}, 0)
        asset = self.deliver(client, bot)["result"]["assets"][0]
        link = asset["downloadUrl"]
        self.assertEqual(int(parse_qs(urlsplit(link).query)["exp"][0]), self.now + 60)
        self.worker.wait_for_cancel = True
        job = client.post(AUTO + "/inspect", json=source(URL + "?other=1"), headers=bot).json()["jobId"]
        self.engine.scheduler.dispatch()
        self.assertTrue(self.worker.started.wait(3))
        limited = client.post(AUTO + "/inspect", json=source(), headers=bot)
        self.assertEqual((limited.status_code, limited.headers["Retry-After"]), (429, "60"))
        cancelling = client.post(f"{AUTO}/jobs/{job}/cancel", json={}, headers=bot)
        self.assertEqual((cancelling.status_code, cancelling.json()["state"]), (202, "cancelling"))
        self.dispatch(client, job, bot, "cancelled")
        self.now += 60
        res = client.get(link, headers=bot | {"Range": "bytes=0-0"})
        self.assertEqual((res.status_code, res.json()["error"]["code"]), (410, "ASSET_EXPIRED"))

    def test_media_rejection_and_cover_have_a_separate_signed_grant(self):
        self.engine.scheduler.host = worker = WorkerBridge(600.001)
        client = self.client()
        bot = authorization(self.engine.auto_auth.issue("封面校验")["token"])

        def cover(_payload, _item, directory):
            path = directory / (hashlib.sha256(JPG).hexdigest() + ".jpg")
            path.write_bytes(JPG)
            return str(path)

        with patch("desktop.app.automation.jobs.fetch_cover", side_effect=cover):
            response = client.post(AUTO + "/deliver", json={"url": PUBLIC}, headers=bot)
            view = self.dispatch(client, response.json()["jobId"], bot, "rejected")
        self.assertEqual(view["error"]["code"], "DURATION_EXCEEDED")
        self.assertEqual(view["preview"]["durationSeconds"], 600.001)
        self.assertEqual(worker.operations, ["probe_url"])
        preview = view["preview"]
        self.assertEqual(Path(preview["coverPath"]).read_bytes(), JPG)
        self.assertEqual(preview["coverUrl"], preview["items"][0]["coverUrl"])
        self.assertEqual(client.get(preview["coverUrl"], headers=bot).content, JPG)
        self.assertEqual(client.head(preview["coverUrl"]).status_code, 401)

    def test_public_missing_either_credential_never_binds(self):
        for password, key in ((False, False), (True, False), (False, True)):
            with self.subTest(password=password, key=key):
                root = self.temp_root()
                prepare_data(root)
                engine = self.new_engine(root)
                if password or key:
                    engine.auto_auth.rotate_admin(PASSWORD if password else None, key)
                engine.settings.update(autoHttp={"mode": "public", "enabled": True})
                discovery = EngineClient(root).discovery
                with (
                    patch("desktop.app.daemon.EngineService", return_value=engine),
                    patch.object(sys, "argv", ["shiying", "--headless", "--web-admin", "--data-dir", str(root)]),
                    patch.dict(os.environ), patch.object(socket.socket, "bind") as bind,
                    patch("logging.exception"), patch("logging.basicConfig"), redirect_stderr(io.StringIO()) as stderr,
                ):
                    self.assertEqual(main(), 1)
                    self.assertIn("强管理员口令和管理员大钥匙", stderr.getvalue())
                    bind.assert_not_called()
                self.assertFalse(discovery.path.exists())

    def test_listening_scope_actual_socket_and_failed_switch_preserves_previous(self):
        listener = self.engine.auto_http = AutoListener(self.engine)
        port = free_port()
        previous = listener.configure({"enabled": True, "port": port})
        self.assertEqual((previous["address"], previous["port"]), ("127.0.0.1", port))
        with socket.socket() as blocker:
            blocker.bind(("127.0.0.1", 0))
            blocked = blocker.getsockname()[1]
            with self.assertRaises(OSError):
                listener.configure({"port": blocked})
        self.assertEqual(listener.state(), previous)
        self.assertEqual(self.engine.settings.get("autoHttp")["port"], port)
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            connection.request("GET", "/admin")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertIn("登录自动化管理台".encode(), response.read())
            connection.request("GET", "/internal/v1/sync")
            self.assertEqual(connection.getresponse().status, 404)
        finally:
            connection.close()
        network = Network("192.168.7.5", 24)
        lan_settings = self.engine.settings.get("autoHttp") | {"mode": "lan", "address": network.address}
        with patch("desktop.app.daemon.private_networks", return_value=[network]):
            with self.assertRaises(ValueError):
                listener._preflight(lan_settings)
            self.engine.auto_auth.rotate_admin(rotate_key=True)
            view, selected = listener._preflight(lan_settings)
            self.assertEqual((view["address"], selected), (network.address, network))
            with self.assertRaises(ValueError):
                listener._preflight(lan_settings | {"address": "192.168.7.9"})
        app = make_app(self.engine, "http://192.168.7.5:8766", "lan", network=network)
        good = self.client(base="http://192.168.7.5:8766", peer="192.168.7.8", app=app)
        other = self.client(base="http://192.168.7.5:8766", peer="192.168.8.8", app=app)
        self.assertEqual(good.get("/admin").status_code, 200)
        self.assertEqual(other.get("/admin", headers={"X-Forwarded-For": "192.168.7.8"}).status_code, 403)

    def test_offline_initialization_uses_stored_scrypt_verifier(self):
        root = self.temp_root()
        with patch("desktop.app.daemon.secret_store", return_value=(self.secret, lambda data, **kw: data)):
            with self.assertRaises(ValueError):
                initialize_admin(root, "short")
            initialize_admin(root, PASSWORD)
        repo = Repository(root / "queue.sqlite3")
        try:
            record = repo.one("SELECT * FROM auto_security WHERE id='admin_password'")
            self.assertEqual(len(record["salt"]), 16)
            expected = hashlib.scrypt(PASSWORD.encode(), salt=record["salt"], maxmem=64 * 1024 * 1024,
                                      dklen=32, **SCRYPT)
            self.assertEqual(record["digest"], expected)
        finally:
            repo.close()

    def test_online_initialization_uses_private_control_plane(self):
        lock = EngineLock(self.root)
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.close)
        server = ControlServer(self.engine)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        discovery = EngineClient(self.root).discovery
        discovery.publish(server.identity)
        self.addCleanup(discovery.remove, self.engine.instance_id)
        with patch("desktop.app.daemon.secret_store") as offline_store:
            initialize_admin(self.root, PASSWORD)
            offline_store.assert_not_called()
        self.assertTrue(self.engine.auto_auth.credentials()["passwordSet"])
