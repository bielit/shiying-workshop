import base64
import errno
import os
import random
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path, PureWindowsPath
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from desktop.app.automation.auth import LOGIN_RECORD_TTL
from desktop.app.config import prepare_data, tool_names
from desktop.app.media_tools import MediaTools
from desktop.app.publish import commit, publish
from desktop.app.repository import Conflict
from desktop.app.service import EngineService
from desktop.app.torrent_policy import parse_torrent_bytes, validate_manifest
from desktop.app.torrent_worker import TorrentSession
from desktop.app.worker_host import StageDeadline, WorkerHost
from desktop.tests import test_auto_media as media, test_auto_store as store, test_torrent_p2 as torrent
from shared.engine import worker
from shared.engine.download import digest, file_signature
from shared.engine.errors import MediaError
from shared.engine.transport import NETWORK_TIMEOUT


def until(condition, timeout=3):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            raise AssertionError("Timed out waiting for worker state")
        time.sleep(.005)


class GatedWorker(store.FileWorker):
    def __init__(self):
        super().__init__()
        self.gates = {}

    def run(self, job, attempt, payload, emit, command, force):
        gate = self.gates.get(payload["url"])
        operation = payload["operation"]
        if operation == "download_and_convert" or gate and operation == "probe_file":
            if operation == "download_and_convert":
                stage = "convert" if payload["url"].endswith("/convert") else "download"
                emit("checkpoint", {"stage": stage})
                emit("progress", {"stage": stage})
            gate.set()
            until(lambda: command() or force.is_set(), timeout=25)
            return "done", {"state": "cancelled"}
        if operation == "probe_url":
            items, _ = media.extractor(12)
            emit("metadata", {"items": items})
            return "done", {"state": "completed", "result": {"count": len(items)}}
        return super().run(job, attempt, payload, emit, command, force)


class DesktopQualityProperties(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="shiying-quality-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        prepare_data(self.root)
        self.secrets = store.MemorySecrets()
        self.now = 1_800_000_000

    def engine(self, host=None):
        service = EngineService(self.root, secrets=(self.secrets, lambda value, **_: value),
                                host=host, clock=lambda: self.now, autostart=False)
        self.addCleanup(service.close)
        return service

    def staged(self, repo, index, data=b"saved content"):
        source = repo.submit([("file", "fixture", f"https://example.invalid/{index}")], {})["sourceIds"][0]
        job = repo.enqueue(source, "", "download_file", {})
        attempt = repo.claim(job, "publishing")["attempt"]
        work = self.root / "work" / job
        work.mkdir(parents=True)
        artifact = work / f"{uuid4().hex}.part"
        artifact.write_bytes(data)
        return job, attempt, artifact

    def test_20_randomized_cancellations_and_private_work_cleanup(self):
        rng = random.Random(81521)
        host = GatedWorker()
        engine = self.engine(host)
        engine.update_auto_settings({"requestsPerMinute": 100, "keyPerMinute": 100,
                                     "callerPerMinute": 100, "maxConcurrent": 2, "callerConcurrent": 2},
                                    engine.get_auto_settings()["settingsRevision"])
        phases = ["queued", "probe", "cover", "download", "convert"] * 4
        rng.shuffle(phases)
        publish_folder = self.root / "cherished"
        job, attempt, artifact = self.staged(engine.repo, "sentinel")
        saved = publish(engine.repo, job, attempt, artifact, publish_folder, "cherished.zip", None,
                        digest(artifact), file_mime="application/zip")
        covers, release = {}, Event()
        self.addCleanup(release.set)

        def cover(payload, item, directory):
            if payload["url"] not in covers:
                return None
            path = directory / f"{uuid4().hex + uuid4().hex}.jpg"
            path.write_bytes(media.JPG)
            covers[payload["url"]].set()
            if not release.wait(25):
                raise AssertionError("Cover gate did not open")
            return str(path)

        with patch("desktop.app.automation.jobs.fetch_cover", side_effect=cover):
            for index in range(0, len(phases), 2):
                release.clear()
                orders, gates = [], []
                for number, phase in enumerate(phases[index:index + 2], start=index):
                    url = f"https://example.invalid/{number}/{phase}"
                    kind = "file" if phase in ("queued", "probe") else "media"
                    request = {"url": url, "sourceType": kind, "waitSeconds": 0}
                    order = (engine.inspect if phase == "cover" else engine.deliver)(request)
                    job_id = order["jobId"]
                    if phase == "queued":
                        engine.cancel_auto_job(job_id)
                    else:
                        gate = Event()
                        (covers if phase == "cover" else host.gates)[url] = gate
                        gates.append(gate)
                    orders.append(job_id)

                def ready():
                    engine.scheduler.dispatch()
                    return all(gate.is_set() for gate in gates)

                try:
                    until(ready, timeout=20)
                except AssertionError:
                    self.fail(f"Cancellation gates did not open for {phases[index:index + 2]}: "
                              f"{[engine.get_auto_job(job) for job in orders]}")
                rng.shuffle(orders)
                for job_id in orders:
                    engine.cancel_auto_job(job_id)
                release.set()
                # Worker cancellation also commits SQLite state and removes private files.
                until(lambda: not engine.scheduler.running, timeout=20)
                self.assertEqual([engine.get_auto_job(job)["state"] for job in orders], ["cancelled"] * 2)
                self.assertFalse(engine.repo.rows("SELECT id FROM auto_runs WHERE reserved_bytes<>0 OR claim_caller IS NOT NULL"))
                for row in engine.repo.snapshot():
                    if row["origin"] == "automation":
                        self.assertFalse(engine.automation.files.work(row["id"]).exists())
        engine.clear_finished_jobs()
        engine.automation.files.sweep(force=True)
        self.assertEqual(Path(saved["path"]).read_bytes(), b"saved content")
        self.assertEqual(len(engine.repo.assets("file")), 1)

    def test_48_automation_deadline_trajectories(self):
        rng = random.Random(27814)
        for n in range(48):
            now = 0
            stage, field = rng.choice((("download", "receivedBytes"), ("convert", "processedMs")))
            total, idle = rng.randrange(20, 45), rng.randrange(4, 11)
            watch = StageDeadline({stage: (total, idle)}, lambda: now)
            watch.observe("checkpoint", {"stage": stage})
            mode = n % 2
            counter = 0
            for now in range(1, total + 1):
                if mode:
                    counter += rng.randint(1, 50)
                watch.observe("progress", {"stage": stage, field: counter})
                if watch.expired():
                    break
            with self.subTest(n=n, stage=stage, mode=mode):
                self.assertEqual(now, total if mode else idle)

    def test_equal_size_segments_and_track_switch_advance_download_until_hard_limit(self):
        now = 0
        watch = StageDeadline({"download": (20 * 60, 90)}, lambda: now)
        watch.observe("progress", {"stage": "download", "receivedBytes": 4096})
        for now in range(15, 20 * 60 + 1, 15):
            track = int(now >= 600)
            segment = (now - track * 600) // 15 + 1
            watch.observe("progress", {"stage": "download", "receivedBytes": 4096, "trackIndex": track})
            watch.observe("checkpoint", {"stage": "download", "completedSegments": segment, "trackIndex": track})
            self.assertEqual(watch.expired(), now == 20 * 60, now)

    def test_repeated_and_replayed_counters_cannot_extend_idle_deadline(self):
        now = 0
        watch = StageDeadline({"download": (20 * 60, 90)}, lambda: now)
        watch.observe("checkpoint", {"stage": "download", "receivedBytes": 4096, "completedSegments": 3})
        for now in range(1, 91):
            watch.observe("progress", {"stage": "download", "receivedBytes": 4096 - now % 2})
            watch.observe("checkpoint", {"stage": "download", "completedSegments": 3 - now % 2})
            self.assertEqual(watch.expired(), now == 90)

    def test_conversion_progress_cannot_extend_thirty_minute_deadline(self):
        now = 0
        watch = StageDeadline({"convert": (30 * 60, 180)}, lambda: now)
        watch.observe("progress", {"stage": "convert"})
        for now in range(60, 30 * 60 + 1, 60):
            watch.observe("progress", {"stage": "convert", "processedMs": now * 500})
            self.assertEqual(watch.expired(), now == 30 * 60)

    def test_sync_refills_device_cache_after_clock_rollback_and_expiry(self):
        engine = self.engine()
        with engine.repo.write() as db:
            db.execute("INSERT INTO devices(id,name,token_key,digest,expires) VALUES (?,?,?,?,?)",
                       ("fixture-device", "Fixture phone", "fixture-lookup", b"fixture-digest",
                        "2030-01-01T12:00:00.000+00:00"))
        with patch("desktop.app.service.utc", return_value="2030-01-01T11:00:00.000+00:00") as clock:
            def devices():
                return [row["id"] for row in engine.sync()["snapshot"]["lan"]["devices"]]

            self.assertEqual(devices(), ["fixture-device"])
            clock.return_value = "2030-01-01T12:00:00.000+00:00"
            self.assertEqual(devices(), [])
            clock.return_value = "2030-01-01T11:59:59.000+00:00"
            self.assertEqual(devices(), ["fixture-device"])
            clock.return_value = "2030-01-01T12:01:00.000+00:00"
            self.assertEqual(devices(), [])

    def test_worker_timeout_terminates_stalled_and_slow_automation(self):
        child = """
import json, sys, time
from shared.engine.contracts import VERSION
print(json.dumps({"type": "ready", "payload": {"version": VERSION}}), flush=True)
start = json.loads(sys.stdin.readline())
job, attempt, body = start["jobId"], start["attempt"], start["payload"]
slow = body["url"].endswith("slow")
stage = "convert" if body["operation"] == "download_and_convert" else "download"
field = "processedMs" if stage == "convert" else "receivedBytes"
for index in range(20):
    print(json.dumps({"type": "progress", "jobId": job, "attempt": attempt,
                      "payload": {"stage": stage, field: index if slow else 0}}), flush=True)
    time.sleep(.03)
print(json.dumps({"type": "done", "jobId": job, "attempt": attempt,
                  "payload": {"state": "completed", "result": {}}}), flush=True)
"""
        real = WorkerHost(self.root)
        bridge = GatedWorker()
        probe = bridge.run
        bridge.run = lambda *args: probe(*args) if args[2]["operation"].startswith("probe_") else real.run(*args)
        engine = self.engine(bridge)
        with patch("desktop.app.worker_host.entry_args", return_value=[sys.executable, "-u", "-c", child]), \
                patch.dict("desktop.app.worker_host.AUTOMATION_STAGE_LIMITS",
                           {"download": (.38, .16), "convert": (.38, .16)}), \
                patch("desktop.app.automation.jobs.fetch_cover", return_value=None):
            for kind, flow in (("file", "stall"), ("file", "slow"), ("media", "stall"), ("media", "slow")):
                with self.subTest(kind=kind, flow=flow):
                    order = engine.deliver({"url": f"https://example.invalid/{kind}/{flow}", "sourceType": kind})
                    job_id = order["jobId"]

                    def done():
                        engine.scheduler.dispatch()
                        return engine.get_auto_job(job_id)["state"] == "failed" and not engine.scheduler.running

                    until(done, timeout=5)
                    self.assertEqual(engine.get_auto_job(job_id)["error"]["code"], "SERVICE_TIMEOUT")
            payload = {"operation": "download_file", "url": "https://example.invalid/manual/slow",
                       "workDir": str(self.root), "threads": 1, "retries": 0}
            kind, result = real.run(str(uuid4()), 1, payload, lambda *_: None, lambda: None, Event())
            self.assertEqual((kind, result["state"]), ("done", "completed"))
        self.assertFalse(engine.repo.rows("SELECT id FROM auto_runs WHERE reserved_bytes<>0 OR claim_caller IS NOT NULL"))
        for row in engine.repo.snapshot():
            self.assertFalse(engine.automation.files.work(row["id"]).exists())

    def test_24_publish_faults_and_precise_extension_uninstall(self):
        rng = random.Random(61120)
        repo = self.engine().repo
        output = self.root / "cherished"
        output.mkdir()
        sentinel = output / "treasure.zip"
        sentinel.write_bytes(b"keeper")
        faults = ["copy", "verify", "rename", "cross_volume"] * 6
        rng.shuffle(faults)
        for i, fault in enumerate(faults):
            job, attempt, artifact = self.staged(repo, i, rng.randbytes(4096))
            sha = digest(artifact)

            def partial_copy(source, target, _length):
                target.write(source.read(8))
                raise OSError(errno.ENOSPC, "fixture disk full")

            def corrupt_copy(source, target, _length):
                target.write(b"?" * len(source.read()))

            def rename(source, destination):
                if source == artifact:
                    raise OSError(errno.EXDEV, "fixture cross-volume")
                raise PermissionError("fixture rename denied")

            copy = {"copy": partial_copy, "verify": corrupt_copy}.get(fault)
            with self.subTest(i=i, fault=fault), \
                    patch("desktop.app.publish.shutil.copyfileobj", side_effect=copy, wraps=shutil.copyfileobj), \
                    patch("desktop.app.publish.commit", side_effect=rename if fault == "cross_volume" else
                          PermissionError("fixture rename denied") if fault == "rename" else commit):
                with self.assertRaises((OSError, MediaError)):
                    publish(repo, job, attempt, artifact, output, sentinel.name, None, sha,
                            file_mime="application/zip", consume=fault == "cross_volume",
                            signature=file_signature(artifact.stat()))
            self.assertEqual(list(output.iterdir()), [sentinel])
            self.assertEqual(digest(artifact), sha)
        root = self.root / "extensions" / "ffmpeg"
        bin_dir = root / "bin"
        bin_dir.mkdir(parents=True)
        for name in tool_names():
            binary = bin_dir / name
            binary.write_bytes(b"fixture binary")
            binary.chmod(0o755)
        custom = [root / "presets.txt", bin_dir / "user-note.txt"]
        for path in custom:
            path.write_bytes(rng.randbytes(72))
        keep = [path.read_bytes() for path in custom]
        with patch("desktop.app.media_tools.find_media_tools",
                   return_value=("extension", *(bin_dir / name for name in tool_names()))):
            MediaTools(self.root, lambda: {}).uninstall(busy=False)
        self.assertFalse(any((bin_dir / name).exists() for name in tool_names()))
        self.assertEqual([path.read_bytes() for path in custom], keep)
        self.assertEqual(sentinel.read_bytes(), b"keeper")

    def test_idle_sync_query_count_and_validated_same_volume_publication(self):
        engine = self.engine()
        repo = engine.repo
        for index in range(40):
            repo.submit([("url", "sample", f"https://example.invalid/{index}")], {})
        calls = []
        with repo.lock:
            repo.db.set_trace_callback(calls.append)
        self.addCleanup(repo.db.set_trace_callback, None)
        first = engine.sync()
        self.assertEqual(len(first["snapshot"]["jobs"]), 40)
        self.assertLessEqual(len(calls), 12)
        calls.clear()
        for _ in range(100):
            self.assertIsNone(engine.sync(first["revision"])["snapshot"])
        self.assertEqual(calls, [])

        job, attempt, artifact = self.staged(repo, "same-volume", b"x" * 256 * 1024)
        signature, sha = file_signature(artifact.stat()), digest(artifact)
        with patch("desktop.app.publish.digest", side_effect=AssertionError("unexpected hash read")), \
                patch("desktop.app.publish.shutil.copyfileobj", side_effect=AssertionError("unexpected copy")):
            asset = publish(repo, job, attempt, artifact, self.root / "saved", "output.zip", None, sha,
                            file_mime="application/zip", consume=True, signature=signature)
        path = Path(asset["path"])
        self.assertFalse(artifact.exists())
        self.assertEqual(file_signature(path.stat())[:4], signature[:4])
        with patch("desktop.app.repository.digest", side_effect=AssertionError("unexpected startup hash")):
            self.assertEqual(repo.recover(), [])
        path.write_bytes(b"y" * path.stat().st_size)
        current = path.stat()
        os.utime(path, ns=(current.st_atime_ns, signature[3] + 1_000_000_000))
        repo.recover()
        self.assertEqual(repo.assets("file")[0]["status"], "missing")
        self.assertIsNotNone(engine.sync(first["revision"])["snapshot"])

    def test_32_login_records_age_out_without_unlocking_active_throttles(self):
        rng = random.Random(5119)
        engine = self.engine()
        keep = set()
        with engine.repo.write() as db:
            for i in range(32):
                age = LOGIN_RECORD_TTL + rng.randint(1, 3600) if i % 2 else rng.randint(0, 250)
                locked = self.now + 200 if i % 4 == 1 else 0
                if age < LOGIN_RECORD_TTL or locked:
                    keep.add(str(i))
                db.execute("INSERT INTO auto_login_limits VALUES (?,?,?,?)", (str(i), 3, locked, self.now - age))
        engine.scheduler.dispatch()
        self.assertEqual({row["bucket"] for row in engine.repo.rows("SELECT bucket FROM auto_login_limits")}, keep)

    def test_48_torrent_paths_and_24_illegal_transitions(self):
        rng = random.Random(64833)
        directory = PureWindowsPath("C:/cherished")
        bad = ("..", "", "C:outside", "a\\b", "NUL", "a. ", "\x00x", "a:b", "x" * 256)
        for i in range(48):
            parts = ["collection", *(f"d{rng.randrange(10000)}" for _ in range(rng.randrange(1, 12))), f"f{i}.bin"]
            if i % 2:
                parts[rng.randrange(len(parts))] = rng.choice(bad)
            entries = [{"path": "/".join(parts), "size": i + 1}, {"path": "collection/other.bin", "size": 1}]
            if i % 2:
                with self.assertRaises(ValueError):
                    validate_manifest(entries)
            else:
                for item in validate_manifest(entries):
                    self.assertTrue(directory.joinpath(*item["path"].split("/")).is_relative_to(directory))
        manager = self.engine().torrents
        for i in range(24):
            task = str(uuid4())
            record = {"id": task, "content_state": rng.choice(("awaiting_selection", "failed", "cancelled")),
                      "user_intent": "cancel", "share_state": "none", "policy_json": "{}"}
            action = rng.choice(("pause", "resume", "stop_seed", "retry_publish"))
            with patch.object(manager, "_task", return_value=record), patch.object(manager, "_update") as update:
                with self.assertRaises(Conflict):
                    manager.action(task, action)
                update.assert_not_called()

    def test_24_private_torrents_never_install_public_fallback_trackers(self):
        rng = random.Random(78438)
        for i in range(24):
            own = f"https://private{i}.example.com/announce/{rng.getrandbits(32):x}"
            extras = [f"https://public{n}.example.org/announce" for n in rng.sample(range(100), 8)]
            raw = torrent.fixture(f"collection{i}".encode(), private=True)
            info = parse_torrent_bytes(raw)
            session = object.__new__(TorrentSession)
            flags = SimpleNamespace(apply_ip_filter=1, disable_lsd=2, disable_dht=4, disable_pex=8,
                                    sequential_download=16, upload_mode=32)
            session.lt = SimpleNamespace(torrent_flags=flags, announce_entry=lambda url: SimpleNamespace(url=url))
            session.proxy, session.loopback, session.handles = None, False, {}
            session.config = {"networkEnabled": False}
            session._options = Mock(return_value=SimpleNamespace(trackers=[]))
            session._native_manifest = Mock(return_value=info["files"])
            handle = Mock()
            handle.get_file_priorities.return_value = [4, 4]
            native = handle.torrent_file.return_value.files.return_value
            native.file_size.return_value, native.piece_length.return_value = 10, 16
            native.file_offset.side_effect = [0, 10]
            session.session = Mock()
            session.session.add_torrent.return_value = handle
            payload = {"taskId": str(uuid4()), "generation": 1}
            result = session.add_metadata(payload | {"torrent": base64.b64encode(raw).decode(),
                                                     "trackers": [own], "extraTrackers": extras})
            self.assertTrue(result["isPrivate"])
            self.assertEqual(session.session.add_torrent.call_args.args[0].trackers, [])
            self.assertEqual(session.handles[payload["taskId"]]["extraTrackers"], [])
            session.apply_selection(payload | {"priorities": [4, 4], "seedOnly": True})
            added = handle.replace_trackers.call_args.args[0]
            self.assertEqual([entry.url for entry in added], [own])
            self.assertTrue(handle.set_flags.call_args.args[0] & flags.disable_dht)
            self.assertTrue(handle.set_flags.call_args.args[0] & flags.disable_pex)

    def test_automation_plain_file_ranges_use_the_full_timeout_and_resniff(self):
        class RangeNet(media.FakeNet):
            def __init__(self, switched):
                self.data, self.ranges, self.switched = b"plain file" * 120_000, [], switched

            def open(self, url, *, headers=None, method="GET", timeout=None):
                interval = headers["Range"].removeprefix("bytes=")
                first, last = map(int, interval.split("-"))
                self.ranges.append((first, last, timeout))
                part = self.data[first:last + 1]
                if self.switched and first == 0 and timeout == NETWORK_TIMEOUT:
                    part = b"ID3" + part[3:]
                return media.FileResponse(part, 206, url, Content_Length=len(part), ETag='"current"',
                                          Content_Range=f"bytes {first}-{last}/{len(self.data)}")

        for switched in (False, True):
            net = RangeNet(switched)
            channel = media.Channel()
            payload = {"operation": "download_file", "url": media.PUBLIC + "/object.bin", "workDir": str(self.root),
                       "automationLimits": media.LIMITS, "threads": 4, "retries": 0, "filename": "object.bin"}
            with patch.object(worker, "Transport", return_value=net):
                worker.perform(payload, str(uuid4()), 1, channel, media.Control())
            self.assertTrue(any(row[2] == NETWORK_TIMEOUT for row in net.ranges))
            if switched:
                self.assertEqual(channel.events[-1][1]["code"], "SOURCE_CHANGED")
            else:
                self.assertEqual(len([row for row in net.ranges if row[2] == NETWORK_TIMEOUT]), 4)
                self.assertEqual(Path(channel.events[-1][1]["result"]["path"]).read_bytes(), net.data)
