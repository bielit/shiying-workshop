"""Process and protocol acceptance checks against isolated data roots."""
import asyncio
import hashlib
import http.client
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from desktop.app.engine_client import PREFIX, EngineClient, EngineUnavailable, proof
from desktop.app.lan.pairing import Pairing
from desktop.app.lan.server import Network, make_app
from desktop.app.platform_runtime import EngineLock, process_command
from desktop.app.repository import Repository, uid, utc
from shared.engine.runtime_paths import read_product_version

OLD_LAN = "/api/v1"
NEW_LAN = "/api/lan/v1"

# Install the same import guard in the engine and in every Python worker it spawns.
GUARDED_ENTRY = r"""
import json
import os
import runpy
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

class NoQt:
    def find_spec(self, name, *_):
        if name.partition(".")[0] in ("PySide6", "PySide2", "PyQt6", "PyQt5", "Qt"):
            os._exit(83)
        return None

sys.meta_path.insert(0, NoQt())
from desktop.app import platform_runtime, worker_host

def guarded(*args):
    return [sys.executable, "-E", "-s", "-B", "-c", os.environ["SHIYING_TEST_GUARD"], *args]

worker_host.entry_args = platform_runtime.entry_args = guarded
probe = worker_host.probe
if os.name == "nt":
    # Some restricted Windows sessions cannot open the user's DPAPI keys.
    # Tests use only synthetic references and no stored account credentials.
    platform_runtime.secret_store = lambda _: (SimpleNamespace(read=lambda _: ""), lambda value, **_: value)

def test_probe(source, tool, **options):
    if source.name == "hold.wav":
        child = subprocess.Popen([sys.executable, "-E", "-s", "-B", "-c", "import time; time.sleep(90)"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        marker = Path(os.environ["SHIYING_DATA_DIR"]) / "processes.json"
        tmp = marker.with_suffix(".pending")
        tmp.write_text(json.dumps([os.getpid(), child.pid]))
        os.replace(tmp, marker)
        child.wait()
    return probe(source, tool, **options)

worker_host.probe = test_probe
runpy.run_module("desktop.app.main", run_name="__main__")
"""


def alive(pid):
    if os.name == "nt":
        from ctypes import wintypes as w
        from desktop.app.platform_win.job_object import api, kernel

        dll = kernel()
        process = api(dll, "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)(0x100000, False, pid)
        if not process:
            return False
        try:
            return api(dll, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)(process, 0) == 258
        finally:
            api(dll, "CloseHandle", w.BOOL, w.HANDLE)(process)
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].strip()[0] != "Z"
    except FileNotFoundError:
        return False


class DaemonTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="shiying-daemon-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.client = EngineClient(self.root)
        self.children = []
        self.addCleanup(self.cleanup)

    def cleanup(self):
        try:
            if any(child.poll() is None for child in self.children):
                identity = self.client.request("hello", timeout=.5)
                self.client.stop(identity["instanceId"])
        except OSError:
            pass
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
        try:
            info = self.client.discovery.read()
            if any(child.pid == info["pid"] for child in self.children):
                self.client.discovery.remove(info["instanceId"])
        except FileNotFoundError:
            pass

    def launch(self, *flags):
        env = os.environ | {"QT_QPA_PLATFORM": "offscreen", "SHIYING_DATA_DIR": str(self.root / "unused"),
                            "SHIYING_TEST_GUARD": GUARDED_ENTRY}
        args = process_command([sys.executable, "-E", "-s", "-B", "-c", GUARDED_ENTRY,
                                "--headless", "--data-dir", str(self.root), *flags], env)
        child = subprocess.Popen(args,
                                 env=env, stdin=subprocess.DEVNULL)
        self.children.append(child)
        return child

    def wait_until(self, predicate, timeout=8):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if result := predicate():
                return result
            time.sleep(.05)
        self.fail("condition did not become true before the deadline")

    def audio(self, name):
        path = self.root / name
        with wave.open(str(path), "wb") as stream:
            stream.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            stream.writeframes(b"\x00\x00" * 4000)
        return path

    def holding_worker(self):
        self.client.command("local", [str(self.audio("hold.wav"))])
        marker = self.root / "processes.json"
        pids = self.wait_until(lambda: json.loads(marker.read_text()) if marker.exists() else None)
        self.assertTrue(all(alive(pid) for pid in pids))
        return pids

    def check_lock(self, held):
        lock = EngineLock(self.root)
        try:
            self.assertEqual(lock.acquire(), not held)
        finally:
            lock.close()

    def test_concurrent_attach_recovers_once_and_rejects_old_generation(self):
        children = [self.launch(), self.launch("--web-admin")]
        with ThreadPoolExecutor(max_workers=2) as threads:
            instances = list(threads.map(lambda _: EngineClient(self.root).wait_ready(), range(2)))
        first = instances[0]
        self.assertEqual({x["instanceId"] for x in instances}, {first["instanceId"]})
        other = next(child for child in children if child.pid != first["pid"])
        self.assertEqual(other.wait(12), 0)
        self.assertFalse((self.root / "unused").exists())
        self.check_lock(held=True)
        log = self.root / "logs" / "engine.log"
        self.assertEqual(log.read_text(encoding="utf-8").count("任务库恢复完成"), 1)
        request = uid()
        self.client.command("settings_update", {"themeMode": "dark"}, request_id=request)
        self.client.command("settings_update", {"themeMode": "light"})
        self.client.command("settings_update", {"themeMode": "dark"}, request_id=request)
        self.assertEqual(self.client.sync()["snapshot"]["settings"]["themeMode"], "light")
        with self.assertRaises(OSError):
            self.client.command("settings_update", {"themeMode": "system"}, request_id=request)
        self.client.stop(first["instanceId"])
        self.check_lock(held=False)
        restarted = self.launch()
        second = self.client.wait_ready(process=restarted)
        self.assertNotEqual(first["instanceId"], second["instanceId"])
        self.assertNotEqual(first["token"], second["token"])
        with self.assertRaises(EngineUnavailable):
            self.client.request("sync", {}, identity=first | {"port": second["port"]})
        # Challenge the actual new generation, then present the obsolete bearer.
        conn = http.client.HTTPConnection("127.0.0.1", second["port"], timeout=2)
        try:
            challenge = "1" * 64
            conn.request("GET", f"{PREFIX}/hello/{challenge}")
            reply = json.loads(conn.getresponse().read())
            self.assertEqual(reply["proof"], proof(second["token"], second["instanceId"], 1, challenge))
            conn.request("POST", f"{PREFIX}/sync", "{}", {"Authorization": "Bearer " + first["token"]})
            self.assertEqual(conn.getresponse().status, 403)
        finally:
            conn.close()
        self.client.stop(second["instanceId"])
        self.assertEqual(restarted.wait(5), 0)

    def test_no_qt_dispatch_and_stop_reaps_worker_tree(self):
        daemon = self.launch()
        identity = self.client.wait_ready(process=daemon)
        path = self.audio("样本 空格.wav")
        self.client.command("local", [str(path), str(path)])
        snapshot = self.wait_until(self.completed_local_probe)
        self.assertEqual(len(snapshot["jobs"]), 1)
        self.assertEqual(snapshot["jobs"][0]["label"], path.name)
        self.assertEqual(snapshot["jobs"][0]["details"]["localProbe"]["audio"]["codec"], "pcm_s16le")
        self.assertEqual(snapshot["home"]["previews"], [])
        self.assertEqual(snapshot["product"], read_product_version())
        self.assertNotIn("reference", snapshot["jobs"][0])

        pids = self.holding_worker()
        self.client.stop(identity["instanceId"])
        self.assertEqual(daemon.wait(5), 0)
        self.wait_until(lambda: not any(alive(pid) for pid in pids))
        self.check_lock(held=False)
        self.assertFalse(self.client.discovery.path.exists())

    def completed_local_probe(self):
        snapshot = self.client.sync()["snapshot"]
        return snapshot if any("localProbe" in job["details"] for job in snapshot["jobs"]) else None

    def test_forced_engine_exit_reaps_worker_tree_and_recovers(self):
        daemon = self.launch()
        first = self.client.wait_ready(process=daemon)
        pids = self.holding_worker()
        daemon.kill()
        daemon.wait(5)
        self.wait_until(lambda: not any(alive(pid) for pid in pids))
        second = self.launch()
        self.assertNotEqual(self.client.wait_ready(process=second)["instanceId"], first["instanceId"])
        snapshot = self.client.sync()["snapshot"]
        self.assertEqual([row["state"] for row in snapshot["jobs"]], ["paused"])

    @unittest.skipUnless(os.name == "nt", "Windows desktop test")
    def test_closing_window_keeps_active_work_and_allows_reattach(self):
        from PySide6.QtWidgets import QApplication
        from desktop.app.controller import Controller
        from desktop.app.ui.window import Window

        self.app = QApplication.instance() or QApplication([])
        daemon = self.launch()
        identity = self.client.wait_ready(process=daemon)
        pids = self.holding_worker()
        self.client.command("settings_update", {"closeMode": "background"})
        controller = Controller(EngineClient(self.root))
        self.addCleanup(controller.close)
        with patch("desktop.app.ui.window.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
            window = Window(controller)
        window.show()
        with patch("desktop.app.ui.window.QTimer.singleShot"):
            self.assertTrue(window.close())
        self.assertFalse(window.isVisible())
        controller.close()
        self.assertTrue(all(alive(pid) for pid in pids))
        self.check_lock(held=True)
        reopened = Controller(EngineClient(self.root))
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.instance_id, identity["instanceId"])
        self.assertEqual(reopened.jobs()[0]["state"], "probing")
        reopened.stop_engine()
        self.assertEqual(daemon.wait(5), 0)
        self.wait_until(lambda: not any(alive(pid) for pid in pids))
        self.check_lock(held=False)


class LanAliasTests(unittest.TestCase):
    def test_both_prefixes_pair_idempotency_events_revoke_and_resume(self):
        with tempfile.TemporaryDirectory(prefix="shiying-lan-test-") as directory:
            root = Path(directory)
            repo = Repository(root / "queue.sqlite3")
            try:
                asyncio.run(self.exercise(repo, root))
            finally:
                repo.close()

    async def exercise(self, repo, root):
        import httpx

        host = "192.168.9.2:8765"
        peer = ("192.168.9.3", 1234)
        active = True
        pairing = Pairing(repo)
        app = make_app(repo, pairing, Network("192.168.9.2", 24), lambda: active)
        transport = httpx.ASGITransport(app=app, client=peer)
        async with httpx.AsyncClient(transport=transport, base_url="http://" + host,
                                     trust_env=False, follow_redirects=False) as client:
            for original, alias in ((OLD_LAN, NEW_LAN), (NEW_LAN, OLD_LAN)):
                with self.subTest(prefix=original):
                    with patch("desktop.app.lan.pairing.secrets.randbelow", return_value=42):
                        code, _ = pairing.issue()
                    self.assertEqual(code, "000042")
                    body = {"code": code, "deviceName": "安卓手机"}
                    self.assertEqual((await client.post(original + "/pair/", json=body)).status_code, 404)
                    paired = await client.post(original + "/pair", json=body)
                    self.assertEqual(paired.status_code, 201)
                    self.assertEqual(paired.json()["apiVersion"], "v1")
                    self.assertEqual((await client.post(alias + "/pair", json=body)).status_code, 403)
                    auth = {"Authorization": "Bearer " + paired.json()["token"], "Idempotency-Key": uid()}
                    spec = {"urls": ["https://example.com/sample"], "presetId": "mp4_hd"}
                    added = await client.post(original + "/jobs", json=spec, headers=auth)
                    self.assertEqual(added.status_code, 202)
                    replay = await client.post(alias + "/jobs", json=spec, headers=auth)
                    self.assertEqual((replay.status_code, replay.json()), (202, added.json()))
                    conflict = await client.post(alias + "/jobs", json=spec | {"presetId": "mp4_chat"}, headers=auth)
                    self.assertEqual(conflict.status_code, 409)
                    batch = await client.get(alias + "/jobs", params={"batchId": added.json()["batchId"]}, headers=auth)
                    job = batch.json()["items"][0]["jobId"]
                    acted = await client.post(original + f"/jobs/{job}/actions", json={"action": "pause"}, headers=auth)
                    self.assertEqual(acted.status_code, 202)
                    self.assertEqual((await client.get(alias + f"/jobs/{job}", headers=auth)).json()["state"], "paused")
                    data = b"12345678"
                    path = root / (job + ".mp4")
                    path.write_bytes(data)
                    asset = uid()
                    repo.finish_publish(job, 0, {"id": asset, "kind": "video", "path": str(path), "name": path.name,
                                                 "mime": "video/mp4", "sizeBytes": len(data), "durationMs": 1000,
                                                 "sha256": hashlib.sha256(data).hexdigest(), "createdAt": utc()})
                    content = f"/assets/{asset}/content"
                    head = await client.head(original + content, headers=auth)
                    self.assertEqual((head.status_code, head.headers["Content-Length"]), (200, "8"))
                    partial = await client.get(alias + content, headers=auth | {"Range": "bytes=3-",
                                                                                "If-Range": head.headers["ETag"]})
                    self.assertEqual((partial.status_code, partial.content, partial.headers["Content-Range"]),
                                     (206, b"45678", "bytes 3-7/8"))
                    self.assertEqual((await client.get(alias + content,
                                                       headers=auth | {"Range": "bytes=8-"})).status_code, 416)
                    self.assertEqual((await client.get(original + content,
                                                       headers=auth | {"Range": "bytes=3-", "If-Range": '"old"'})).content,
                                     data)

                    device = paired.json()["deviceId"]
                    oldest = repo.one("SELECT min(seq) AS n FROM events WHERE device=?", (device,))["n"]
                    with repo.write() as db:
                        db.execute("DELETE FROM events WHERE seq=?", (oldest,))

                    async def capture(path, min_chunks):
                        nonlocal active
                        chunks = []
                        status = []
                        disconnected = asyncio.Event()
                        headers = [(k.lower().encode(), v.encode()) for k, v in
                                   (auth | {"Host": host, "Last-Event-ID": str(oldest)}).items()]
                        scope = {"type": "http", "asgi": {"version": "3.0"}, "method": "GET", "scheme": "http",
                                 "path": path, "root_path": "", "headers": headers, "query_string": b"",
                                 "client": peer, "server": (host.split(":")[0], 8765), "http_version": "1.1"}

                        async def receive():
                            await disconnected.wait()
                            return {"type": "http.disconnect"}

                        async def send(message):
                            nonlocal active
                            if message["type"] == "http.response.start":
                                status.append(message["status"])
                            elif message["body"]:
                                chunks.append(message["body"])
                                if len(chunks) >= min_chunks:
                                    active = False
                                    disconnected.set()

                        try:
                            await asyncio.wait_for(app(scope, receive, send), 3)
                            self.assertEqual(status, [200])
                            return b"".join(chunks)
                        finally:
                            active = True

                    for prefix in (original, alias):
                        stream = await capture(prefix + "/events", 2)
                        self.assertIn(b"event: reset", stream)
                        self.assertIn(b"event: job", stream)
                        self.assertNotIn(f"id: {oldest}\n".encode(), stream)
                    pairing.revoke(device)
                    for prefix in (original, alias):
                        self.assertEqual((await client.get(prefix + "/assets", headers=auth)).status_code, 401)
