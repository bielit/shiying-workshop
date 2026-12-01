import hashlib
import importlib.util
import tempfile
import unittest
import uuid
from pathlib import Path

from desktop.app.lan.library import byte_range
from desktop.app.lan.pairing import ApiError, Pairing
from desktop.app.lan.server import Network, make_app
from desktop.app.repository import Conflict, Repository, uid, utc


class LanTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.repo = Repository(self.root / "test.sqlite")
        self.addCleanup(self.repo.close)
        self.now = 10
        self.pairing = Pairing(self.repo, clock=lambda: self.now)

    def status(self, want, method, *args):
        with self.assertRaises(ApiError) as error:
            method(*args)
        self.assertEqual(error.exception.status, want)

    def test_pair_limit_expiry_one_use_and_revoke(self):
        code, deadline = self.pairing.issue()
        self.assertRegex(code, r"^\d{6}$")
        self.assertEqual(deadline, 130)
        self.now = deadline
        self.status(403, self.pairing.pair, code, "手机")
        code, _ = self.pairing.issue()
        wrong = f"{(int(code) + 1) % 1_000_000:06d}"
        for attempt in range(5):
            self.status(429 if attempt == 4 else 403, self.pairing.pair, wrong, "手机")
        self.status(429, self.pairing.pair, code, "手机")
        code, _ = self.pairing.issue()
        result = self.pairing.pair(code, "手机")
        auth = "Bearer " + result["token"]
        self.status(403, self.pairing.pair, code, "手机")
        self.assertEqual(self.pairing.authenticate(auth), result["deviceId"])
        self.pairing.revoke(result["deviceId"])
        self.status(401, self.pairing.authenticate, auth)

    def test_network_range_and_idempotency(self):
        network = Network("192.168.7.3", 24)
        self.assertTrue(network.permits("192.168.7.9"))
        for value in ("192.168.8.9", "127.0.0.1", "100.64.1.1", "8.8.8.8", "::1", "192.168.7.255"):
            self.assertFalse(network.permits(value))
        self.assertEqual(byte_range("bytes=1-3", 8), (1, 3))
        self.assertEqual(byte_range("bytes=-3", 8), (5, 7))
        self.assertEqual(byte_range("bytes=3-", 8), (3, 7))
        with self.assertRaises(ValueError):
            byte_range("bytes=8-", 8)
        device = self.pairing.pair(self.pairing.issue()[0], "手机")["deviceId"]
        key = str(uuid.uuid4())
        inputs = [("url", "网址", "https://example.com/1")]
        self.assertEqual(self.repo.submit(inputs, {}, device, key, "A"),
                         self.repo.submit(inputs, {}, device, key, "A"))
        with self.assertRaises(Conflict):
            self.repo.submit(inputs, {}, device, key, "B")

    @unittest.skipUnless(importlib.util.find_spec("fastapi") and importlib.util.find_spec("httpx"),
                         "未安装手机联动接口的依赖")
    def test_api(self):
        import asyncio
        import httpx

        async def check():
            app = make_app(self.repo, self.pairing, Network("192.168.1.2", 24))
            base = "http://192.168.1.2:8765/api/v1"
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("8.8.8.8", 8)), base_url=base) as bad:
                response = await bad.get("assets", headers={"X-Forwarded-For": "192.168.1.8"})
                self.assertEqual(response.status_code, 403)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("192.168.1.8", 9)), base_url=base) as client:
                result = await client.post("pair", json={"code": self.pairing.issue()[0], "deviceName": "手机"})
                self.assertEqual(result.status_code, 201, result.text)
                info = result.json()
                client.headers.update({"Authorization": "Bearer " + info["token"], "Idempotency-Key": uid()})
                body = {"urls": ["https://example.com/video"], "presetId": "mp4_hd"}
                submitted = await client.post("jobs", json=body)
                self.assertEqual(submitted.status_code, 202, submitted.text)
                self.assertEqual((await client.post("jobs", json=body)).json(), submitted.json())
                self.assertEqual((await client.post("jobs", json=body | {"presetId": "mp4_chat"})).status_code, 409)
                jobs = await client.get("jobs", params={"batchId": submitted.json()["batchId"]})
                self.assertEqual(jobs.status_code, 200)
                job = jobs.json()["items"][0]["jobId"]
                path = self.root / "sample.mp4"
                path.write_bytes(b"12345678")
                asset = uid()
                self.repo.finish_publish(job, 0, {"id": asset, "kind": "video", "path": str(path), "name": path.name,
                    "mime": "video/mp4", "sizeBytes": 8, "durationMs": 1000,
                    "sha256": hashlib.sha256(b"12345678").hexdigest(), "createdAt": utc()})
                request = "assets/" + asset + "/content"
                partial = await client.get(request, headers={"Range": "bytes=1-3"})
                self.assertEqual((partial.status_code, partial.content), (206, b"234"))
                self.assertEqual(partial.headers["Content-Range"], "bytes 1-3/8")
                self.assertEqual((await client.head(request, headers={"Range": "bytes=8-"})).status_code, 416)
                whole = await client.get(request, headers={"Range": "bytes=1-3", "If-Range": '"old"'})
                self.assertEqual((whole.status_code, whole.content), (200, b"12345678"))
                self.pairing.revoke(info["deviceId"])
                self.assertEqual((await client.get("assets")).status_code, 401)

        asyncio.run(check())
