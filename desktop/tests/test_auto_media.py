import io
import os
import socket
import subprocess
import tempfile
import unittest
from contextlib import nullcontext
from email.message import Message
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from uuid import uuid4

from desktop.app.config import media_tool
from desktop.tests import test_auto_store as store_fixtures
from desktop.tests.test_auto_store import FileWorker
from shared.engine import presets, worker
from shared.engine.download import Control
from shared.engine.errors import MediaError
from shared.engine.extract import catalog
from shared.engine.ipc import RULES, validate
from shared.engine.probe import probe
from shared.engine.transport import Transport


PUBLIC = "https://example.invalid/clip"
LIMITS = {"targetBytes": 50_000_000, "maxDurationMs": 600_000, "workBudgetBytes": 274_000_000}
META_INFO = {"index": 0, "width": 1280, "height": 720, "sar": 1, "rotation": 0,
             "codec": "h264", "profile": "Main", "level": 31, "pixel": "yuv420p",
             "field": "progressive", "transfer": "bt709", "fps": 30, "durationMs": 600_000}
AUDIO_INFO = {"index": 1, "codec": "aac", "profile": "LC", "channels": 2, "rate": 48_000,
              "durationMs": 600_000}
JPG = b"\xff\xd8\xff\xe0test-cover"


class Channel:
    def __init__(self, callback=None):
        self.events = []
        self.callback = callback

    def emit(self, kind, job, attempt, payload):
        event = {"type": kind, "jobId": job, "attempt": attempt, "payload": payload}
        validate(event, RULES[kind])
        self.events.append((kind, payload))
        if self.callback:
            self.callback(kind, payload)


class FakeNet:
    def bounded_metadata(self, **options):
        return nullcontext()

    def diagnostic(self, url):
        return {"host": "example.invalid", "trace": [], "proxyMode": "direct"}

    def redact_values(self):
        return ()


class FileResponse:
    def __init__(self, data, status, url, **headers):
        self.data = io.BytesIO(data)
        self.status, self.url = status, url
        self.headers = Message()
        for name, value in headers.items():
            self.headers[name.replace("_", "-")] = str(value)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.data.close()

    def read(self, size):
        return self.data.read(size)

    def abort(self):
        self.data.close()


class RangeFallbackNet(FakeNet):
    def __init__(self, data, declared=None):
        self.data, self.declared = data, declared if declared is not None else len(data)
        self.calls = []

    def open(self, url, *, headers=None, method="GET", timeout=None):
        range_header = (headers or {}).get("Range")
        self.calls.append((method, range_header))
        if range_header == "bytes=0-0":
            raise HTTPError(url, 405, "range probe unsupported", {}, None)
        return FileResponse(self.data, 200, url, Content_Length=self.declared,
                            Content_Type="application/octet-stream")


def extractor(duration, *, audio_only=False, live=False):
    formats = ([{"format_id": "a", "url": PUBLIC + ".aac", "protocol": "https",
                 "vcodec": "none", "acodec": "aac", "filesize": 24_000}] if audio_only else
               [{"format_id": "v", "url": PUBLIC + ".mp4", "protocol": "https", "acodec": "aac",
                 "width": 1280, "height": 720, "fps": 30, "tbr": 1000}])
    return catalog({"id": "clip", "title": "检查样本", "uploader": "测试作者", "duration": duration,
                    "is_live": live, "formats": formats,
                    "thumbnails": [{"url": PUBLIC + ".jpg", "width": 320}]}, automation=True)


class WorkerBridge(FileWorker):
    def __init__(self, duration):
        super().__init__()
        self.duration = duration
        self.operations = []

    def run(self, job, attempt, payload, emit, command, force):
        op = payload["operation"]
        self.operations.append(op)
        result = Channel(emit)
        with patch.object(worker, "Transport", return_value=FakeNet()), \
                patch.object(worker, "extract", side_effect=lambda *args, **kw: extractor(self.duration)), \
                patch.object(worker, "bounded_duration", return_value=None), \
                patch.object(worker.Downloader, "track", side_effect=AssertionError("unexpected media download")):
            worker.perform(payload, job, attempt, result, Control())
        return result.events[-1]


class AutoMediaTests(unittest.TestCase):
    def setUp(self):
        base = Path(os.environ.get("SHIYING_DATA_DIR") or tempfile.gettempdir())
        base.mkdir(parents=True, exist_ok=True)
        directory = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def payload(self, operation, **extra):
        return {"operation": operation, "url": PUBLIC, "workDir": str(self.root),
                "remote": True, "allowFakeIp": True, "automationLimits": LIMITS, **extra}

    def run_worker(self, payload):
        channel = Channel()
        validate(payload, RULES["start"]["properties"]["payload"])
        worker.perform(payload, str(uuid4()), 1, channel, Control())
        return channel.events

    def test_precise_duration_boundary_and_author_metadata(self):
        for seconds, expected in ((600.000, None), (600.001, "DURATION_EXCEEDED"), (600.0001, "DURATION_EXCEEDED")):
            with self.subTest(seconds=seconds):
                with patch.object(worker, "Transport", return_value=FakeNet()), \
                        patch.object(worker, "extract", return_value=extractor(seconds)), \
                        patch.object(worker.Downloader, "track") as track:
                    events = self.run_worker(self.payload("probe_url"))
                meta = next(data["items"][0] for kind, data in events if kind == "metadata")
                self.assertEqual(meta["reasonCode"], expected)
                self.assertEqual(meta["durationMs"], 600_000 if expected is None else 600_001)
                self.assertEqual(meta["author"], "测试作者")
                self.assertGreater(meta["qualities"][0]["estimatedBytes"], 50_000_000)
                track.assert_not_called()

    def test_unknown_live_and_expired_ticket_recheck_precede_download(self):
        for seconds, live, expected in ((None, False, "DURATION_UNKNOWN"),
                                        (25, True, "LIVE"), (600.001, False, "DURATION_EXCEEDED")):
            with self.subTest(reason=expected):
                with patch.object(worker, "Transport", return_value=FakeNet()), \
                        patch.object(worker, "extract", return_value=extractor(seconds, live=live)), \
                        patch.object(worker, "bounded_duration", return_value=None) as bounded, \
                        patch.object(worker.Downloader, "track") as track:
                    events = self.run_worker(self.payload("download_and_convert", mediaId="clip"))
                self.assertEqual(events[-1][0], "error")
                self.assertEqual(events[-1][1]["code"], expected)
                track.assert_not_called()
                self.assertEqual(bounded.call_count, 1 if seconds is None else 0)

    def test_hls_duration_uses_only_vod_manifest(self):
        playlist = b"#EXTM3U\n#EXTINF:599.9,\nsegment-a.ts\n#EXTINF:0.101,\nsegment-b.ts\n#EXT-X-ENDLIST\n"
        net = Mock()
        net.small.return_value = (playlist, PUBLIC)
        self.assertEqual(worker.hls_duration(PUBLIC, net, {}), 600_001)
        net.small.assert_called_once()
        net.small.return_value = (playlist.replace(b"#EXT-X-ENDLIST", b""), PUBLIC)
        with self.assertRaises(MediaError) as exc:
            worker.hls_duration(PUBLIC, net, {})
        self.assertEqual(exc.exception.code, "LIVE")

    def test_50mb_600s_budget_and_second_attempt_formula(self):
        self.assertEqual(presets.target_kbps(50_000_000, 600_000), 626)
        info = {"video": [META_INFO], "audio": [AUDIO_INFO], "durationMs": 600_000}
        source = self.root / "sample"
        source.touch()
        plan, rate = presets.target_plan("mp4_chat", source, info, self.root, 50_000_000, {})
        self.assertEqual(rate, 626)
        command = plan["commands"][-1]
        for flag, value in (("-b:v", "530k"), ("-b:a", "96k"), ("-c:v", "libx264"),
                            ("-profile:a", "aac_low"), ("-pix_fmt", "yuv420p"), ("-movflags", "+faststart")):
            self.assertEqual(command[command.index(flag) + 1], value)
        attempts = []

        def encode(plan, *args):
            attempts.append(plan)
            result = Path(plan["output"])
            result.touch()
            size = 55_000_000 if len(attempts) == 1 else 48_000_000
            return {"path": str(result), "sizeBytes": size}

        with patch.object(presets, "execute", side_effect=encode):
            final = presets.execute_target("mp4_chat", source, info, self.root, LIMITS, "", Control(), Mock())
        self.assertEqual(final["sizeBytes"], 48_000_000)
        self.assertEqual(len(attempts), 2)
        total = 626 * 50_000_000 * 94 // (100 * 55_000_000)
        flags = attempts[1]["commands"][-1]
        self.assertEqual(flags[flags.index("-b:v") + 1], f"{total - 96}k")
        self.assertFalse(Path(attempts[0]["output"]).exists())

    def test_second_oversize_has_no_result_and_no_output(self):
        info = {"video": [META_INFO], "audio": [], "durationMs": 600_000}
        source = self.root / "source"
        source.touch()
        attempts = []

        def encode(plan, *args):
            path = Path(plan["output"])
            path.touch()
            attempts.append(path)
            return {"path": str(path), "sizeBytes": 55_000_000}

        with patch.object(presets, "execute", side_effect=encode):
            with self.assertRaises(MediaError) as exc:
                presets.execute_target("mp4_chat", source, info, self.root, LIMITS, "", Control(), Mock())
        self.assertEqual(exc.exception.code, "SIZE_UNACHIEVABLE")
        self.assertEqual(len(attempts), 2)
        self.assertTrue(all(not path.exists() for path in attempts))

    def test_plain_file_head_fallback_and_oversize_without_transfer(self):
        net = RangeFallbackNet(b"plain text")
        with patch.object(worker, "Transport", return_value=net):
            events = self.run_worker(self.payload("download_file", filename="clip", threads=4))
        self.assertEqual(events[-1][0], "done")
        out = events[-1][1]["result"]
        self.assertEqual(Path(out["path"]).read_bytes(), b"plain text")
        self.assertIn(("HEAD", None), net.calls)
        self.assertEqual(net.calls.count(("GET", None)), 1)
        oversized = RangeFallbackNet(b"none", declared=50_000_001)
        with patch.object(worker, "Transport", return_value=oversized):
            events = self.run_worker(self.payload("download_file", filename="clip"))
        self.assertEqual(events[-1][1]["code"], "FILE_TOO_LARGE")
        self.assertNotIn(("GET", None), oversized.calls)
        disguised = RangeFallbackNet(b"\x00\x00\x00\x18ftypisom")
        with patch.object(worker, "Transport", return_value=disguised), \
                patch.object(worker, "extract", return_value=extractor(600.001)) as extract:
            events = self.run_worker(self.payload("probe_file"))
        extract.assert_called_once()
        self.assertEqual(events[0][1]["items"][0]["reasonCode"], "DURATION_EXCEEDED")

    def make_media(self, want_video):
        source = self.root / ("source.mp4" if want_video else "source.wav")
        ffmpeg, ffprobe = map(str, (media_tool("ffmpeg"), media_tool("ffprobe")))
        cmd = [ffmpeg, "-nostdin", "-v", "error"]
        if want_video:
            cmd += ["-f", "lavfi", "-i", "testsrc2=size=160x90:rate=15"]
        cmd += ["-f", "lavfi", "-i", "sine=frequency=800:sample_rate=48000", "-t", "1.5"]
        cmd += ["-c:v", "libx264", "-c:a", "aac"] if want_video else ["-c:a", "pcm_s16le"]
        subprocess.run(cmd + [str(source)], capture_output=True, check=True, timeout=25)
        return source, ffmpeg, ffprobe

    def test_real_ffmpeg_synthetic_mp3_m4a_mp4_and_gif(self):
        for want_video in (False, True):
            source, ffmpeg, ffprobe = self.make_media(want_video)
            info = probe(source, ffprobe, automation=True)
            choices = (("mp4_chat", "mp4", "aac", "h264"), ("gif_clip", "gif", None, "gif")) if want_video else (
                ("audio_mp3", "mp3", "mp3", None), ("audio_m4a", "m4a", "aac", None))
            for preset, extension, audio, video in choices:
                with self.subTest(preset=preset):
                    result = presets.execute_target(preset, source, info, self.root, LIMITS, ffprobe,
                                                    Control(), Mock(), binary=ffmpeg)
                    path = Path(result["path"])
                    actual = probe(path, ffprobe, automation=True)
                    self.assertEqual(path.suffix, "." + extension)
                    self.assertEqual(next((x["codec"] for x in actual["audio"]), None), audio)
                    self.assertEqual(next((x["codec"] for x in actual["video"]), None), video)
                    self.assertLessEqual(path.stat().st_size, LIMITS["targetBytes"])

    def test_remote_fake_ip_pins_with_https_and_proxy_option(self):
        def records(host, port, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.1.15", port))]

        with patch("socket.getaddrinfo", side_effect=records), patch("socket.create_connection") as conn, \
                patch("shared.engine.transport.tls_context") as tls:
            target = Transport(mode="direct", remote=True, allow_fake_ip=True)
            target._connect("https://example.invalid/", 15)
            conn.assert_called_once_with(("198.18.1.15", 443), 15)
            tls.return_value.wrap_socket.assert_called_once_with(conn.return_value, server_hostname="example.invalid")
            conn.reset_mock()
            with self.assertRaises(MediaError):
                Transport(mode="direct", remote=True, allow_fake_ip=False)._connect(PUBLIC, 1)
            conn.assert_not_called()
            with patch("shared.engine.transport.socks_connect") as socks:
                proxy = Transport(mode="manual", url="socks5h://127.0.0.1:1080", remote=True, allow_fake_ip=True)
                proxy._connect("http://example.invalid/", 2)
                socks.assert_called_once()
                self.assertEqual(socks.call_args.args[-2:], ("198.18.1.15", 80))

    def test_remote_rejects_all_real_private_answers_and_redirect(self):
        denied = ["127.0.0.1", "10.0.0.4", "172.16.0.4", "192.168.0.4", "169.254.169.254",
                  "224.0.0.1", "::1", "fd00:ec2::254", "fe80::1", "ff02::1", "::ffff:192.168.0.4"]
        net = Transport(mode="direct", remote=True, allow_fake_ip=True, allow_loopback=True)
        for bad in denied:
            records = [(0, 0, 0, "", (ip, 80)) for ip in ("1.1.1.1", bad)]
            with self.subTest(ip=bad), patch("socket.getaddrinfo", return_value=records), \
                    patch("socket.create_connection") as connect:
                with self.assertRaises(MediaError) as exc:
                    net._connect("http://example.invalid/", 1)
                self.assertEqual(exc.exception.code, "DESTINATION")
                connect.assert_not_called()

        redirect = b"HTTP/1.1 302 Found\r\nLocation: http://169.254.169.254/\r\nContent-Length: 0\r\n\r\n"
        fake_socket = Mock()
        fake_socket.makefile.return_value = io.BytesIO(redirect)
        with patch("socket.getaddrinfo", side_effect=lambda host, port, **kw: [
                (0, 0, 0, "", ("1.1.1.1" if host == "example.invalid" else host, port))]), \
                patch("socket.create_connection", return_value=fake_socket) as connect:
            with self.assertRaises(MediaError) as exc:
                net.open("http://example.invalid/")
            self.assertEqual(exc.exception.code, "DESTINATION")
            connect.assert_called_once()
            self.assertIn(b"Host: example.invalid", fake_socket.sendall.call_args.args[0])


class AutoMediaReceiptTests(unittest.TestCase):
    # Reuse the real service fixture without inheriting its independent test cases.
    setUp = store_fixtures.AutoStoreTests.setUp
    start = store_fixtures.AutoStoreTests.start
    stop_instance = store_fixtures.AutoStoreTests.stop_instance
    dispatch_until = store_fixtures.AutoStoreTests.dispatch_until

    def test_rejection_preserves_title_duration_and_registered_cover(self):
        self.worker = WorkerBridge(600.001)
        svc = self.start()

        def cover(payload, item, directory):
            import hashlib
            output = directory / (hashlib.sha256(JPG).hexdigest() + ".jpg")
            output.write_bytes(JPG)
            return str(output)

        with patch("desktop.app.automation.jobs.fetch_cover", side_effect=cover):
            work = svc.deliver({"url": PUBLIC})
            view = self.dispatch_until(work, "rejected")
        self.assertEqual(view["error"]["code"], "DURATION_EXCEEDED")
        self.assertEqual(view["preview"]["title"], "检查样本")
        self.assertEqual(view["preview"]["durationSeconds"], 600.001)
        self.assertEqual(Path(view["preview"]["coverPath"]).read_bytes(), JPG)
        self.assertEqual(self.worker.operations, ["probe_url"])
        self.assertEqual(svc.repo.assets(), [])
        self.assertEqual([row["role"] for row in svc.list_auto_assets()], ["cover"])

