"""P2 acceptance using the pinned Windows worker and isolated loopback peers."""
import base64
import hashlib
import json
import os
import socket
import socketserver
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Lock, Thread
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from desktop.app import torrent_runtime
from desktop.app import torrent_publish
from desktop.app.config import TORRENT_DEFAULTS, prepare_data
from desktop.app.repository import Repository
from desktop.app.service import EngineService
from desktop.app.torrent_manager import TorrentManager, TorrentWorkerError
from desktop.app.torrent_policy import (Bencode, PUBLIC_TRACKERS, _probe_dht, _probe_tracker,
                                        build_network_policy, diagnose_torrent_network, filter_trackers,
                                        parse_magnet, parse_torrent_bytes)
from desktop.app.torrent_worker import DHT_BOOTSTRAP_NODES, TorrentSession, detect_outbound_ips
from shared.engine.errors import MediaError
from shared.engine.probe import NO_WINDOW
from shared.engine.runtime_paths import SOURCE_ROOT

WHEEL = SOURCE_ROOT / "desktop" / ".local" / "cache" / torrent_runtime.WHEEL_FILENAME
A = bytes(range(256)) * 80
B = bytes(reversed(range(256))) * 80
PIECE = 32768


def bencode(value):
    if isinstance(value, bytes):
        return str(len(value)).encode("ascii") + b":" + value
    if isinstance(value, int):
        return b"i" + str(value).encode("ascii") + b"e"
    if isinstance(value, list):
        return b"l" + b"".join(map(bencode, value)) + b"e"
    return b"d" + b"".join(bencode(k) + bencode(v) for k, v in sorted(value.items())) + b"e"


def fixture(name=b"collection", *, private=False, files=None, single=False):
    data = {"a.bin": A, "b.bin": B}
    info = {b"name": name, b"piece length": PIECE}
    raw = B if single else A + B
    info[b"pieces"] = b"".join(hashlib.sha1(raw[i:i+PIECE], usedforsecurity=False).digest()
                               for i in range(0, len(raw), PIECE))
    if private:
        info[b"private"] = 1
    if single:
        info[b"length"] = len(B)
    else:
        info[b"files"] = files if files is not None else [
            {b"length": len(value), b"path": [key.encode("ascii")]} for key, value in data.items()]
    return bencode({b"info": info})


def peer_main(data, torrent, destination, mode):
    lt, _, _ = torrent_runtime.load_libtorrent(Path(data) / "extensions" / "torrent" / torrent_runtime.VERSION)
    session = lt.session({"listen_interfaces": "127.0.0.1:0", "enable_dht": False, "enable_lsd": False,
                          "enable_upnp": False, "enable_natpmp": False,
                          "enable_incoming_utp": False, "enable_outgoing_utp": False}, 0)
    session.add_extension(lt.create_ut_metadata_plugin)
    params = lt.add_torrent_params()
    params.ti = lt.torrent_info(Path(torrent).read_bytes())
    params.save_path = str(destination)
    params.flags &= ~(lt.torrent_flags.paused | lt.torrent_flags.auto_managed)
    if mode == "seed":
        params.flags |= lt.torrent_flags.seed_mode
    elif mode == "selected":
        params.file_priorities = [0, 4]
    handle = session.add_torrent(params)
    deadline = time.monotonic() + 5
    while not session.is_listening() and time.monotonic() < deadline:
        time.sleep(0.05)
    print(json.dumps({"port": session.listen_port()}), flush=True)
    try:
        for line in sys.stdin:
            request = json.loads(line)
            if request.get("stop"):
                break
            if request.get("port"):
                handle.connect_peer(("127.0.0.1", request["port"]))
            status = handle.status()
            print(json.dumps({"downloaded": status.all_time_download, "uploaded": status.all_time_upload,
                              "finished": status.is_finished, "peers": status.num_peers}), flush=True)
    finally:
        session.remove_torrent(handle)
        del session
    torrent_runtime.finish_worker_process(0)


class TorrentNetworkPolicyTests(unittest.TestCase):
    def test_live_discovery_counts_and_view_defaults(self):
        session = TorrentSession.__new__(TorrentSession)
        session.notify = Mock()
        session.session = Mock()
        session.session.pop_alerts.return_value = []
        session.session.status.return_value.dht_nodes = 42
        session.proxy, session.loopback = None, False
        session.config = {"networkEnabled": True, "enableDht": True}
        handle = Mock()
        handle.is_paused.return_value = False
        handle.status.return_value = SimpleNamespace(
            list_peers=305, paused=False, state="downloading_metadata", total_wanted_done=0, total_wanted=0,
            download_payload_rate=0, upload_payload_rate=0, num_peers=7, num_seeds=0, all_time_upload=0,
            all_time_download=0, total_payload_upload=0, total_payload_download=0)
        handle.get_peer_info.return_value = [SimpleNamespace(client=client, flags=flags, connecting=128, handshake=64)
                                             for client, flags in ((b"peer", 0), (b"", 0), (b"connecting", 128),
                                                                   (b"handshaking", 64))]
        success = {"start_sent": True, "fails": 0, "last_error": {"value": 0}}
        failed = success | {"last_error": {"value": 1}}
        handle.trackers.return_value = [
            {"endpoints": [{"info_hashes": [{}, success]}, {"info_hashes": [success]}]},
            {"endpoints": [success]},
            {"verified": True, "endpoints": [{"info_hashes": [failed]}]},
            {"endpoints": [{"info_hashes": [{"fails": 0}]}]},
        ]
        session.handles = {"task": {"taskId": "task", "generation": 1, "handle": handle, "info": None,
                                    "selected": False, "run": True, "finished": False}}
        manager = TorrentManager.__new__(TorrentManager)
        manager._live = {}
        manager._network = None
        row = dict.fromkeys(("title", "source_kind", "origin", "created_at", "error_code", "error_message",
                             "updated_at", "user_intent", "destination", "infohash_v1", "infohash_v2",
                             "downloaded_bytes", "uploaded_bytes", "total_bytes", "seeding_seconds"))
        row.update(id="task", content_state="metadata", share_state="none", selected_bytes=0, policy_json="{}")
        expected = {"listPeers": 305, "handshakedPeers": 1, "workingTrackers": 2, "dhtNodes": 42}
        self.assertEqual({key: manager._view(row)[key] for key in expected}, dict.fromkeys(expected, 0))
        session.tick()
        tick = session.notify.call_args.args[1]["tasks"][0]
        session.session.status.assert_called_once_with()
        self.assertEqual({key: tick[key] for key in expected}, expected)
        manager._live["task"] = tick
        manager._network = {"proxy": None}
        self.assertEqual({key: manager._view(row)[key] for key in expected}, expected)
        self.assertIs(manager._view(row)["usingProxy"], False)

        del handle.status.return_value.list_peers
        handle.get_peer_info.side_effect = RuntimeError
        handle.trackers.side_effect = RuntimeError
        session.session.status.side_effect = RuntimeError
        session.tick()
        tick = session.notify.call_args.args[1]["tasks"][0]
        self.assertEqual({key: tick[key] for key in expected}, dict.fromkeys(expected, 0))
        session.session.status.reset_mock()
        session.proxy = SimpleNamespace(healthy=Event())
        session.tick()
        session.session.status.assert_not_called()
        self.assertEqual(session.notify.call_args.args[1]["tasks"][0]["dhtNodes"], 0)

    def test_default_route_does_not_send(self):
        ipv4, ipv6 = Mock(), Mock()
        ipv4.getsockname.return_value = ("192.168.1.2", 49800)
        ipv6.getsockname.return_value = ("fe80::1%4", 49801, 0, 4)
        with patch("desktop.app.torrent_worker.socket.socket",
                   side_effect=[nullcontext(ipv4), nullcontext(ipv6)]):
            self.assertEqual(detect_outbound_ips(), ["192.168.1.2"])
        for sock in (ipv4, ipv6):
            sock.connect.assert_called_once()
            sock.send.assert_not_called()
            sock.sendto.assert_not_called()

    def test_network_diagnosis_modes_and_safe_copy(self):
        address = "socks5://sample-user:sample-password@8.8.4.4:1080"
        trackers = [f"https://node{i}.example.org/announce" for i in range(18)]
        settings = TORRENT_DEFAULTS | {"torrentTrackers": trackers}
        module = "desktop.app.torrent_policy."
        with (patch(module + "_probe_tracker", return_value=True) as tracker,
              patch(module + "_probe_dht", return_value=False) as dht,
              patch(module + "_probe_proxy", return_value=True) as endpoint,
              patch("desktop.app.torrent_worker.detect_outbound_ips", return_value=["8.8.4.4"]) as interface):
            blocked = diagnose_torrent_network(lambda: {"mode": "direct"}, settings)
            self.assertEqual(blocked["level"], "warn")
            self.assertIn("16 个公开加速节点可用", blocked["summary"])
            self.assertEqual([row["status"] for row in blocked["items"]], ["ok", "ok", "ok", "warn"])
            self.assertEqual(tracker.call_count, 16)
            self.assertEqual(dht.call_count, 5)
            self.assertTrue(all(call.args[1] is None for call in tracker.call_args_list))
            endpoint.assert_not_called()

            dht.return_value = True
            direct = diagnose_torrent_network(lambda: {"mode": "direct"}, settings)
            self.assertEqual(direct["level"], "ok")
            self.assertIn("5 / 5", direct["items"][3]["detail"])

            for mock in (tracker, dht, interface):
                mock.reset_mock()
            proxy_settings = settings | {"torrentUseProxy": True}
            proxied = diagnose_torrent_network(lambda: {"mode": "manual", "url": address}, proxy_settings)
            self.assertEqual(proxied["level"], "ok")
            self.assertEqual([row["status"] for row in proxied["items"]], ["ok", "info", "ok", "info"])
            endpoint.assert_called_once()
            self.assertEqual(endpoint.call_args.args[0], address)
            self.assertTrue(all(call.args[1] == address for call in tracker.call_args_list))
            dht.assert_not_called()
            interface.assert_not_called()

            endpoint.return_value = False
            offline = diagnose_torrent_network(lambda: {"mode": "manual", "url": address}, proxy_settings)
            self.assertEqual(offline["level"], "error")
            self.assertIn("无法连接到代理端口", offline["items"][0]["detail"])

            tracker.reset_mock()
            invalid = diagnose_torrent_network(lambda: {"mode": "manual", "url": address + "/bad"}, proxy_settings)
            self.assertEqual(invalid["level"], "error")
            self.assertIn("手动代理地址为空或无效", invalid["summary"])
            tracker.assert_not_called()
            dht.assert_not_called()

            with patch(module + "build_network_policy", side_effect=MediaError("PROXY", raw=address)):
                unsafe_error = diagnose_torrent_network(lambda: {"mode": "manual"}, proxy_settings)

        for result in (blocked, direct, proxied, offline, invalid, unsafe_error):
            self.assertIsInstance(result["checkedAt"], float)
            self.assertEqual([item["key"] for item in result["items"]], ["mode", "interface", "trackers", "dht"])
            display = result["summary"] + "".join(item["label"] + item["detail"] for item in result["items"])
            self.assertNotRegex(display, r"(?i)DHT|UDP|TCP|HTTPS?|Tracker|SOCKS5|IP|NAT|libtorrent|bencode")
            for sensitive in ("sample-user", "sample-password", "8.8.4.4"):
                self.assertNotIn(sensitive, json.dumps(result, ensure_ascii=False))

    def test_diagnosis_returns_when_probes_do_not_finish(self):
        release = Event()
        module = "desktop.app.torrent_policy."
        with (patch(module + "PROBE_TIMEOUT", 0.12),
              patch(module + "_probe_tracker", side_effect=lambda *_: release.wait(2)),
              patch(module + "_probe_dht", side_effect=lambda *_: release.wait(2)),
              patch("desktop.app.torrent_worker.detect_outbound_ips", return_value=[])):
            try:
                started = time.monotonic()
                result = diagnose_torrent_network(lambda: {"mode": "direct"}, TORRENT_DEFAULTS)
                self.assertLess(time.monotonic() - started, 1)
                self.assertEqual([row["status"] for row in result["items"]], ["ok", "warn", "error", "warn"])
            finally:
                release.set()

    def test_tracker_probe_sends_neutral_fingerprint_and_reads_only_prefix(self):
        response, connection = Mock(), Mock()
        connection.getresponse.return_value = nullcontext(response)
        response.status, response.read.return_value = 200, b"d"
        with patch("desktop.app.torrent_policy.Transport") as transport:
            transport.return_value._connect.return_value = (connection, False, {})
            url = "https://example.org/a?compact=0&custom=value"
            self.assertTrue(_probe_tracker(url, None, time.monotonic() + 2.5))
            transport.assert_called_once_with("direct", None, timeout=2.5, remote=True)
            method, target = connection.request.call_args.args
            self.assertEqual(method, "GET")
            self.assertEqual(parse_qs(urlsplit(target).query)["info_hash"], ["\0" * 20])
            self.assertEqual(parse_qs(urlsplit(target).query)["compact"], ["1"])
            self.assertEqual(parse_qs(urlsplit(target).query)["numwant"], ["1"])
            self.assertEqual(parse_qs(urlsplit(target).query)["custom"], ["value"])
            response.read.assert_called_once_with(1)
            response.read.reset_mock()
            response.status = 302
            self.assertFalse(_probe_tracker(url, None, time.monotonic() + 2.5))
            response.read.assert_not_called()
            address = "socks5://127.0.0.1:1080"
            self.assertFalse(_probe_tracker(url, address, time.monotonic() + 2.5))
            transport.assert_called_with("manual", address, timeout=2.5, remote=False)

    def test_dht_probe_checks_response_transaction(self):
        stream = Mock()
        target = (socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("8.8.8.8", 6881))
        with (patch("desktop.app.torrent_policy.socket.getaddrinfo", return_value=[target]),
              patch("desktop.app.torrent_policy.socket.socket", return_value=nullcontext(stream))):
            def reply(_):
                query = Bencode(stream.send.call_args.args[0]).decode()
                self.assertEqual(query[b"q"], b"ping")
                self.assertEqual(query[b"y"], b"q")
                return bencode({b"r": {b"id": bytes(20)}, b"t": query[b"t"], b"y": b"r"})

            stream.recv.side_effect = reply
            self.assertTrue(_probe_dht("example.org:6881", time.monotonic() + 2.5))
            stream.send.assert_called_once()
            stream.recv.side_effect = lambda _: bencode({b"r": {b"id": bytes(20)}, b"t": b"", b"y": b"r"})
            self.assertFalse(_probe_dht("example.org:6881", time.monotonic() + 2.5))

    def test_windows_system_proxy_routes(self):
        address = "http://127.0.0.1:7890"
        static = {"http": address, "https": address}
        bypass = {"no": "192.168.*,*.steampowered.com,<local>"}
        registry = {"ProxyEnable": 1, "ProxyOverride": "10.*;192.168.*;*.steampowered.com;<local>"}
        system = {"mode": "system"}
        settings = TORRENT_DEFAULTS | {"torrentUseProxy": True}
        with (patch("desktop.app.torrent_policy.os", SimpleNamespace(name="nt")),
              patch("desktop.app.platform_win.proxy.registry") as read_registry,
              patch("desktop.app.torrent_policy.getproxies") as get_routes,
              patch("desktop.app.torrent_policy.getproxies_environment") as get_env,
              patch("urllib.request.getproxies_registry", create=True, return_value=static) as registry_routes):
            cases = [
                (registry, {}, static | bypass, address),
                (registry, bypass, bypass, address),
                ({"ProxyEnable": 0}, {}, {}, None),
                ({"ProxyEnable": 0}, bypass, bypass, None),
                ({"AutoConfigURL": "https://example.org/config.pac"}, static, static, address),
                ({"AutoDetect": 1}, {"socks5": "socks5://127.0.0.1:1080"},
                 {"socks5": "socks5://127.0.0.1:1080"} | bypass, "socks5://127.0.0.1:1080"),
            ]
            for current, env, routes, expected in cases:
                with self.subTest(current=current, routes=routes):
                    read_registry.return_value, get_env.return_value, get_routes.return_value = current, env, routes
                    policy = build_network_policy(system, settings)
                    self.assertEqual(policy["proxy"], expected)
                    self.assertIs(policy["enableDht"], expected is None)
            registry_routes.assert_called_once_with()
            for current, env, routes, message in (
                ({"AutoConfigURL": "https://example.org/config.pac"}, {}, static, "自动代理"),
                ({"AutoDetect": 1}, {"http": address}, {}, "自动代理"),
                ({}, {}, {"http": address}, "不完整"),
                ({}, {}, {"all": address, "https": "http://127.0.0.1:1234"}, "不统一"),
                ({}, {}, {"all": "bad"}, "不完整"),
            ):
                with self.subTest(current=current, routes=routes):
                    read_registry.return_value, get_env.return_value, get_routes.return_value = current, env, routes
                    with self.assertRaises(MediaError) as exc:
                        build_network_policy(system, settings)
                    self.assertEqual(exc.exception.code, "PROXY")
                    self.assertIn(message, exc.exception.details["raw"])
            get_routes.reset_mock()
            self.assertIsNone(build_network_policy(system, TORRENT_DEFAULTS)["proxy"])
            self.assertIsNone(build_network_policy({"mode": "direct"}, settings)["proxy"])
            get_routes.assert_not_called()
        self.assertEqual(build_network_policy({"mode": "manual", "url": address}, settings)["proxy"], address)
        for invalid in (None, "", "file:///bad"):
            with self.subTest(invalid=invalid), self.assertRaises(MediaError) as exc:
                build_network_policy({"mode": "manual", "url": invalid}, settings)
            self.assertEqual(exc.exception.code, "PROXY")

    def test_session_discovery_settings(self):
        native = Mock(__version__="test")
        native.alert.category_t = SimpleNamespace(status_notification=1, storage_notification=2,
                                                 error_notification=4, tracker_notification=8)
        session = TorrentSession(native, ".", Mock())
        for enabled, dht, loopback, proxy in (
            (False, False, False, False),
            (True, True, False, False),
            (True, False, False, False),
            (True, True, True, False),
            (True, True, False, True),
        ):
            with self.subTest(enabled=enabled, dht=dht, loopback=loopback, proxy=proxy):
                session.loopback = loopback
                session.proxy = SimpleNamespace(native_url="http://127.0.0.1:7890") if proxy else None
                session._session(session.config | {"networkEnabled": enabled, "enableDht": dht})
                settings = native.session.call_args.args[0]
                direct = enabled and not proxy
                public_direct = direct and not loopback
                self.assertEqual(settings["dht_bootstrap_nodes"], DHT_BOOTSTRAP_NODES if public_direct and dht else "")
                for key, value in {
                    "enable_dht": public_direct and dht, "enable_lsd": False,
                    "enable_upnp": public_direct, "enable_natpmp": public_direct,
                    "enable_incoming_utp": direct, "enable_outgoing_utp": direct,
                    "prefer_udp_trackers": direct, "enable_incoming_tcp": direct,
                    "announce_to_all_trackers": True, "announce_to_all_tiers": True,
                }.items():
                    self.assertIs(settings[key], value, key)
                self.assertEqual(bool(settings["listen_interfaces"]), direct)
                if enabled and not (direct and loopback):
                    self.assertEqual(settings["out_enc_policy"], 0)
                    self.assertTrue(settings["prefer_rc4"])
        self.assertIn(len(PUBLIC_TRACKERS), range(15, 31))
        self.assertEqual(filter_trackers(PUBLIC_TRACKERS), list(PUBLIC_TRACKERS))

    def test_metadata_trackers_and_flags_follow_known_privacy(self):
        native = Mock(__version__="test")
        flag_names = ("apply_ip_filter", "disable_lsd", "disable_dht", "disable_pex", "paused", "upload_mode",
                      "default_dont_download", "override_trackers", "override_web_seeds", "duplicate_is_error")
        flags = native.torrent_flags = SimpleNamespace(**{name: 1 << i for i, name in enumerate(flag_names)})
        native.alert.category_t = SimpleNamespace(status_notification=1, storage_notification=2,
                                                 error_notification=4, tracker_notification=8)
        session = TorrentSession(native, ".", Mock())
        session.loopback = False
        original = "https://original.example.org/announce"
        supplied = "http://supplied.example.org/announce"
        extra = "udp://extra.example.org:6969/announce"
        raw = fixture(private=True)
        info = parse_torrent_bytes(raw)
        uri = f"magnet:?xt=urn:btih:{info['infohashV1']}&tr={original}"
        common = {"generation": 1, "trackers": [supplied], "extraTrackers": [extra]}
        magnet = common | {"taskId": str(uuid4()), "uri": uri}
        file = common | {"taskId": str(uuid4()), "torrent": base64.b64encode(raw).decode("ascii")}
        handle = session.session.add_torrent.return_value
        handle.is_paused.return_value = True
        handle.torrent_file.return_value.info_section.return_value = info["torrentBytes"][7:-1]
        with (patch.object(session, "_path", return_value="."),
              patch.object(session, "_native_manifest", return_value=info["files"]),
              patch.object(session, "_replace_trackers") as replace):
            session.add_metadata(magnet)
            params = session.session.add_torrent.call_args.args[0]
            self.assertEqual(params.trackers, [original, supplied, extra])
            self.assertTrue(params.flags & flags.default_dont_download)
            self.assertFalse(params.flags & (flags.upload_mode | flags.disable_dht | flags.disable_pex))
            record = session.handles[magnet["taskId"]]
            session._metadata(record)
            self.assertFalse(record["run"])
            self.assertTrue(record["info"]["isPrivate"])
            handle.pause.assert_called_once_with()
            handle.set_flags.assert_called_once_with(session._network_flags(True))
            self.assertTrue(handle.set_flags.call_args.args[0] & flags.disable_dht)
            self.assertTrue(handle.set_flags.call_args.args[0] & flags.disable_pex)
            replace.assert_called_once_with(handle, [original])
            native.add_torrent_params.return_value = SimpleNamespace()
            session.add_metadata(file)
            params = session.session.add_torrent.call_args.args[0]
            self.assertEqual(params.trackers, [])
            for flag in (flags.disable_dht, flags.disable_pex, flags.upload_mode):
                self.assertTrue(params.flags & flag)


class TorrentP2Tests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="shiying-p2-", ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        prepare_data(self.root)
        self.engine = None
        self.addCleanup(self.close_engine)

    def close_engine(self):
        if self.engine is not None:
            self.engine.close()
            self.engine = None

    def start_engine(self, mode="stop", *, autostart=False, proxy=True):
        repo = Repository(self.root / "queue.sqlite3")
        try:
            self.engine = EngineService(self.root, repo=repo, autostart=autostart)
        except BaseException:
            repo.close()
            raise
        self.engine.owns_repo = True
        if proxy:
            self.engine.set_proxy("direct", "")
        self.engine.update_settings({"torrentSeedMode": mode})
        return self.engine

    def install(self):
        if os.name != "nt":
            self.skipTest("The pinned wheel targets Windows")
        self.assertTrue(WHEEL.is_file(), f"Missing P2 acceptance wheel {WHEEL}")
        torrent_runtime.extract_wheel(WHEEL, self.root / "extensions" / "torrent" / torrent_runtime.VERSION)
        local = patch.dict(os.environ, {"SHIYING_TORRENT_ALLOW_LOOPBACK": "1"})
        self.enterContext(local)

    def peer(self, torrent, folder, mode="seed"):
        args = [sys.executable, "-B", "-m", "desktop.tests.test_torrent_p2", "--peer",
                str(self.root), str(torrent), str(folder), mode]
        process = subprocess.Popen(args, cwd=SOURCE_ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, creationflags=NO_WINDOW, text=True, encoding="utf-8")
        self.addCleanup(self.stop_peer, process)
        first = process.stdout.readline()
        if not first:
            self.fail(process.stderr.read())
        return process, json.loads(first)["port"]

    @staticmethod
    def stop_peer(process):
        try:
            if process.poll() is None:
                process.stdin.write('{"stop":true}\n')
                process.stdin.flush()
                process.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            process.kill()
            process.wait(5)
        finally:
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()

    @staticmethod
    def peer_call(process, **command):
        process.stdin.write(json.dumps(command) + "\n")
        process.stdin.flush()
        return json.loads(process.stdout.readline())

    def seed_fixture(self, name="collection", *, single=False, private=False):
        torrent = self.root / (name + ".torrent")
        torrent.write_bytes(fixture(name.encode("ascii"), single=single, private=private))
        peer_folder = self.root / ("peer-" + name)
        payload = peer_folder if single else peer_folder / name
        payload.mkdir(parents=True)
        if single:
            (payload / name).write_bytes(B)
        else:
            (payload / "a.bin").write_bytes(A)
            (payload / "b.bin").write_bytes(B)
        _, port = self.peer(torrent, peer_folder)
        return torrent, port

    def wait(self, predicate, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if result := predicate():
                return result
            time.sleep(0.12)
        self.fail(f"Timed out. Torrent rows: {self.engine.torrents.jobs() if self.engine else []}")

    def row(self, task_id):
        return self.engine.torrents._task(task_id)

    def state(self, task_id, key, expected):
        row = self.row(task_id)
        if row[key] == expected:
            return row
        if row["content_state"] == "failed" and expected != "failed":
            self.fail(f"{row['error_code']} {row['error_message']}")
        return None

    def connect(self, task_id, port):
        manager = self.engine.torrents
        try:
            manager.call("connect_test_peer", manager._rpc(self.row(task_id)) | {"host": "127.0.0.1", "port": port})
        except TorrentWorkerError as error:
            if error.code not in ("NO_HANDLE", "UNKNOWN_COMMAND"):
                raise

    def preview(self, torrent):
        job = self.engine.execute("torrent_add_file", [str(torrent)])
        self.wait(lambda: self.state(job["id"], "content_state", "awaiting_selection"))
        return job["id"]

    def download(self, task_id, port, *, index=1):
        self.engine.execute("torrent_confirm", [task_id, [index], None, True])
        self.wait_download(task_id, port, "published")

    def wait_download(self, task_id, port, expected):
        def transfer():
            if self.state(task_id, "content_state", expected):
                return True
            if self.row(task_id)["content_state"] == "downloading":
                self.connect(task_id, port)
            return False
        self.wait(transfer)

    def test_real_cross_piece_selection_partfile_and_magnet_manifest(self):
        self.install()
        self.start_engine()
        torrent, port = self.seed_fixture()
        expected = parse_torrent_bytes(torrent.read_bytes())
        uri = "magnet:?xt=urn:btih:" + expected["infohashV1"] + "&ws=http://127.0.0.1/never"
        task_id = self.engine.execute("torrent_add_magnet", [uri])["id"]

        def preview():
            row = self.state(task_id, "content_state", "awaiting_selection")
            if not row and self.row(task_id)["content_state"] == "metadata":
                self.connect(task_id, port)
            return row

        self.wait(preview)
        manifest = self.engine.execute("torrent_list_files", [task_id, "B.BIN", "bin", 0, 1])
        self.assertEqual(manifest["files"], [{"index": 1, "path": "collection/b.bin",
                                             "size": len(B), "selected": False}])
        self.assertFalse(self.engine.torrents.jobs()[0]["isPrivate"])
        self.assertEqual(self.engine.torrents.list_collections(), [])
        private = self.root / "torrents" / task_id / "payload"
        self.assertEqual(list(private.rglob("*")), [])
        self.assertEqual(self.row(task_id)["downloaded_bytes"], 0)
        loopback = self.engine.torrents.call("status", {})
        for key in ("dhtEnabled", "upnpEnabled", "natPmpEnabled"):
            self.assertFalse(loopback[key], loopback)
        self.download(task_id, port)
        self.assertEqual(self.row(task_id)["share_state"], "none")
        self.assertEqual(self.engine.torrents.call("status", {})["torrentCount"], 0)
        self.assertFalse((private / "collection" / "a.bin").exists())
        self.assertTrue(any("parts" in p.name.lower() for p in private.iterdir()), list(private.iterdir()))
        target = self.root / "downloads" / "collection"
        self.assertEqual([p.relative_to(target).as_posix() for p in target.rglob("*")], ["b.bin"])
        self.assertEqual(hashlib.sha256((target / "b.bin").read_bytes()).digest(), hashlib.sha256(B).digest())
        sync = self.engine.sync()["snapshot"]
        self.assertNotIn("files", sync["torrentJobs"][0])
        self.assertEqual(sync["torrentCollections"][0]["fileCount"], 1)

    def test_v2_single_file_uses_the_tree_filename(self):
        self.install()
        self.start_engine()
        path = self.root / "single-v2.torrent"
        tree_root = hashlib.sha256(B[:16384]).digest() + hashlib.sha256(B[16384:]).digest()
        path.write_bytes(bencode({b"info": {b"meta version": 2, b"name": b"v2 label", b"piece length": PIECE,
                                             b"file tree": {b"v2.bin": {b"": {b"length": len(B),
                                                                                b"pieces root": hashlib.sha256(tree_root).digest()}}}}}))
        source = self.root / "v2-peer"
        source.mkdir()
        (source / "v2.bin").write_bytes(B)
        _, port = self.peer(path, source)
        task_id = self.preview(path)
        row = self.row(task_id)
        self.assertIsNone(row["infohash_v1"])
        self.assertEqual(len(row["infohash_v2"]), 64)
        self.assertFalse(self.engine.torrents.jobs()[0]["isMultiFile"])
        self.download(task_id, port, index=0)
        self.assertEqual((self.root / "downloads" / "v2.bin").read_bytes(), B)

    def test_share_ratio_stops_real_upload_even_after_default_change(self):
        self.install()
        self.start_engine("moderate")
        self.engine.update_settings({"torrentShareRatio": 0.5})
        torrent, port = self.seed_fixture("ratio")
        task_id = self.preview(torrent)
        self.engine.update_settings({"torrentSeedMode": "forever", "torrentShareRatio": 50.0})
        self.download(task_id, port)
        self.assertEqual(self.row(task_id)["share_state"], "seeding")
        reader, _ = self.peer(torrent, self.root / "second-peer", "selected")
        listen = self.engine.torrents.call("status", {})["listenPort"]
        self.peer_call(reader, port=listen)
        result = self.wait(lambda: self.state(task_id, "share_state", "stopped_ratio"))
        self.assertGreaterEqual(result["uploaded_bytes"] / result["downloaded_bytes"], 0.5)
        self.wait(lambda: self.peer_call(reader)["downloaded"] > 0, timeout=5)
        self.assertEqual(self.engine.torrents.call("status", {})["torrentCount"], 0)

    def test_active_seed_time_excludes_pause_and_resume_reuses_private_data(self):
        self.install()
        self.start_engine("moderate")
        self.engine.update_settings({"torrentSeedMinutes": 1, "torrentShareRatio": 100.0})
        elapsed = [0.0]
        self.engine.torrents.seed_clock = lambda: time.monotonic() + elapsed[0]
        torrent, port = self.seed_fixture("timer", single=True, private=True)
        task_id = self.preview(torrent)
        self.assertTrue(self.engine.torrents.jobs()[0]["isPrivate"])
        self.download(task_id, port, index=0)
        self.wait(lambda: self.row(task_id)["seeding_seconds"] > 0)
        self.engine.execute("torrent_action", [task_id, "pause"])
        previous = self.row(task_id)["seeding_seconds"]
        self.assertGreater(self.row(task_id)["resume_gen"], 0)
        elapsed[0] += 600
        self.assertEqual(self.engine.torrents.call("status", {})["torrentCount"], 0)
        self.engine.execute("torrent_action", [task_id, "resume"])
        self.wait(lambda: self.row(task_id)["seeding_seconds"] > previous)
        self.assertLess(self.row(task_id)["seeding_seconds"], previous + 5)
        elapsed[0] += 61
        self.wait(lambda: self.state(task_id, "share_state", "stopped_time"))
        self.assertEqual(self.engine.torrents.call("status", {})["torrentCount"], 0)
        self.assertEqual((self.root / "downloads" / "timer").read_bytes(), B)

    def test_forever_seeding_and_two_real_legacy_download_slots(self):
        self.install()
        self.enterContext(patch.dict(os.environ, {"SHIYING_ALLOW_LOOPBACK": "1"}))
        self.start_engine("forever")
        torrent, port = self.seed_fixture("parallel")
        task_id = self.preview(torrent)
        self.download(task_id, port)
        self.assertEqual(self.row(task_id)["share_state"], "seeding")
        requests, fetched = Event(), Event()
        seen, lock = set(), Lock()

        class Files(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def respond(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(B)))
                self.end_headers()

            def do_HEAD(self):
                self.respond()

            def do_GET(self):
                with lock:
                    seen.add(self.path)
                    if len(seen) == 2:
                        requests.set()
                if fetched.wait(15):
                    self.respond()
                    self.wfile.write(B)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Files)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        jobs = []
        for name in ("one.bin", "two.bin"):
            source = str(uuid4())
            with self.engine.repo.write() as db:
                batch = self.engine.repo.insert_batch(db, {})
                db.execute("INSERT INTO sources(id,batch,kind,label,reference) VALUES (?,?,'file',?,?)",
                           (source, batch, name, f"{base}/{name}"))
            self.engine.execute("download_file", [source, name, 1])
            job = self.engine.repo.one("SELECT id FROM jobs WHERE source=?", (source,))
            jobs.append(job["id"])
        self.engine.scheduler.thread.start()
        try:
            self.assertTrue(requests.wait(15), [self.engine.repo.job(job) for job in jobs])
            with self.engine.scheduler.lock:
                self.assertEqual(set(self.engine.scheduler.running), set(jobs))
            self.assertEqual(self.row(task_id)["share_state"], "seeding")
            self.assertEqual(self.engine.torrents.call("status", {})["torrentCount"], 1)
        finally:
            fetched.set()
        self.wait(lambda: all(self.engine.repo.job(job)["state"] == "completed" for job in jobs))
        assets = self.engine.repo.assets("file")
        self.assertEqual({asset["job"] for asset in assets}, set(jobs))
        for asset in assets:
            self.assertEqual(Path(asset["path"]).read_bytes(), B)
        self.engine.execute("torrent_action", [task_id, "stop_seed"])
        self.assertEqual(self.row(task_id)["user_intent"], "stop_seed")
        self.assertEqual(self.engine.torrents.call("status", {})["torrentCount"], 0)
        self.close_engine()
        self.start_engine("forever", autostart=True)
        self.engine.torrents.start()
        self.wait(lambda: self.engine.torrents._dispatcher.is_alive())
        self.assertEqual(self.row(task_id)["share_state"], "stopped_manual")
        self.assertEqual(self.engine.torrents.call("status", {})["torrentCount"], 0)

    def test_publish_cleanup_recovery_disk_budget_and_library_independence(self):
        self.install()
        self.start_engine("forever")
        torrent, port = self.seed_fixture("library")
        task_id = self.preview(torrent)
        with patch("desktop.app.torrent_publish.shutil.disk_usage", return_value=type("Disk", (), {"free": 0})()):
            with self.assertRaises(MediaError) as error:
                self.engine.execute("torrent_confirm", [task_id, [1]])
        self.assertEqual(error.exception.code, "DESTINATION")
        self.assertEqual(self.row(task_id)["content_state"], "awaiting_selection")

        real_copy = torrent_publish._copy

        def interrupted_copy(*args):
            real_copy(*args)
            raise OSError("Injected destination interruption")

        with patch.object(torrent_publish, "_copy", side_effect=interrupted_copy):
            self.engine.execute("torrent_confirm", [task_id, [1]])
            self.wait_download(task_id, port, "failed")
        destination = self.root / "downloads"
        self.assertEqual(list(destination.glob("*.pending")), [])
        self.assertEqual(self.engine.execute("torrent_list_collections", []), [])

        publisher = self.engine.torrents.publisher
        with patch.object(publisher, "_record", side_effect=OSError("Injected post-rename interruption")):
            self.engine.execute("torrent_action", [task_id, "retry_publish"])
            self.wait(lambda: (destination / "library" / "b.bin").exists())
            self.wait(lambda: self.state(task_id, "content_state", "failed"))
        record = self.engine.repo.one("SELECT * FROM torrent_publish_intents WHERE task_id=?", (task_id,))
        self.assertIsNotNone(record)
        self.close_engine()
        self.start_engine("forever", autostart=True)
        self.wait(lambda: self.row(task_id)["content_state"] == "published")
        collection, = self.engine.execute("torrent_list_collections", [])
        self.assertEqual(collection["id"], record["collection_id"])
        self.assertEqual(self.engine.repo.rows("SELECT * FROM torrent_publish_intents"), [])
        path = destination / "library" / "b.bin"
        moved = destination / "moved.bin"
        path.rename(moved)
        files = self.engine.execute("torrent_collection_files", [collection["id"]])
        self.assertEqual(files[0]["status"], "missing")
        self.assertEqual(self.row(task_id)["share_state"], "seeding")
        manager = self.engine.torrents
        self.wait(lambda: manager._live.get(task_id, {}).get("activeSeed"))
        reader, _ = self.peer(torrent, self.root / "third-peer", "selected")
        self.peer_call(reader, port=manager.call("status", {})["listenPort"])
        self.wait(lambda: self.peer_call(reader)["downloaded"] > 0)
        self.engine.execute("torrent_action", [task_id, "delete"])
        self.assertEqual(moved.read_bytes(), B)
        self.assertEqual(self.engine.execute("torrent_list_collections", [])[0]["id"], collection["id"])
        self.assertEqual(self.engine.torrents.jobs(), [])

    def test_unsafe_inputs_rejected_before_queue_and_tracker_values_hidden(self):
        self.start_engine()
        self.engine.torrents.proxy_fn = lambda: {"mode": "manual", "url": ""}
        torrent = self.root / "invalid.torrent"
        paths = [
            [[b"..", b"a"], [b"b"]],
            [[b"C:", b"a"], [b"b"]],
            [[b"CON.txt"], [b"b"]],
            [[b"foo"], [b"FOO", b"bar"]],
            [[b"foo", b"bar"], [b"FOO"]],
            [["é".encode()], ["E\u0301".encode()]],
            [[b"nice"], [b"bad."]],
            [[b"x"] * 33, [b"b"]],
        ]
        for invalid in paths:
            with self.subTest(paths=invalid):
                torrent.write_bytes(fixture(files=[{b"length": len(B), b"path": path} for path in invalid]))
                with self.assertRaises(ValueError):
                    self.engine.execute("torrent_add_file", [str(torrent)])
        for raw in (b"x" * (8 * 1024**2 + 1), b"l" * 33 + b"e" * 33,
                    fixture(files=[{b"length": 0, b"path": [str(i).encode()]} for i in range(10001)]),
                    b"l" + b"i0e" * 200001 + b"e"):
            torrent.write_bytes(raw)
            with self.assertRaises(ValueError):
                self.engine.execute("torrent_add_file", [str(torrent)])
        self.assertEqual(self.engine.torrents.jobs(), [])
        data = parse_magnet("magnet:?xt=urn:btih:" + "A" * 32 +
                            "&tr=http://127.0.0.1/a&tr=udp://[ff02::1]:80/a"
                            "&tr=https://tracker.example.org/token-123/announce"
                            "&as=http://evil.example.org/&xs=http://evil.example.org/"
                            "&ws=http://evil.example.org/&x.pe=127.0.0.1:42")
        self.assertEqual(data["infohashV1"], "0" * 40)
        self.assertEqual(data["trackers"], ["https://tracker.example.org/token-123/announce"])
        self.assertNotIn("evil", data["uri"])
        receipt = self.engine.execute("torrent_add_magnet", [data["uri"]])
        self.assertNotIn("token-123", json.dumps(receipt))
        self.assertNotIn("token-123", json.dumps(self.engine.sync()["snapshot"]))
        for dirname in ("torrents", "secrets", "extensions", "automation_temp-private", "automation_temp-another"):
            with self.subTest(dirname=dirname), self.assertRaises(MediaError):
                self.engine.torrents.publisher.destination(self.root / dirname / "sub")

    def test_strict_proxy_pause_and_no_direct_listener(self):
        self.install()
        self.start_engine(proxy=False)
        self.engine.update_settings({"torrentUseProxy": True,
                                     "torrentTrackers": ["http://93.184.216.34:8080/extra/announce"]})
        requested = []
        answered = Event()
        announced = Event()
        extra_announced = Event()

        class Socks(socketserver.StreamRequestHandler):
            def handle(self):
                first = self.rfile.read(2)
                if first != b"\x05\x01":
                    return
                method = self.rfile.read(1)
                self.wfile.write(b"\x05\x02")
                version, size = self.rfile.read(2)
                user = self.rfile.read(size)
                secret = self.rfile.read(self.rfile.read(1)[0])
                self.wfile.write(b"\x01\x00")
                command, kind = self.rfile.read(4)[1::2]
                requested.append((method, version, user, secret, command))
                host = socket.inet_ntop(socket.AF_INET if kind == 1 else socket.AF_INET6,
                                      self.rfile.read(4 if kind == 1 else 16))
                self.rfile.read(2)
                self.wfile.write(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
                answered.set()
                if host == "93.184.216.34":
                    self.connection.settimeout(5)
                    first = self.rfile.readline(4096)
                    if first.startswith(b"GET /passkey/announce?") and b"info_hash=" in first:
                        announced.set()
                    if first.startswith(b"GET /extra/announce?") and b"info_hash=" in first:
                        extra_announced.set()
                    body = b"d8:intervali1800e5:peers0:e"
                    self.wfile.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: " +
                                     str(len(body)).encode() + b"\r\n\r\n" + body)

        server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Socks)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        address = f"socks5://user:secret@127.0.0.1:{server.server_address[1]}"
        manager = self.engine.torrents
        manager.proxy_fn = lambda: {"mode": "manual", "url": address}
        try:
            uri = ("magnet:?xt=urn:btih:" + "a" * 40 + "&tr=udp://tracker.example.org:1337/announce"
                   "&tr=http://93.184.216.34:8080/passkey/announce")
            task_id = self.engine.execute("torrent_add_magnet", [uri])["id"]
            self.assertTrue(answered.wait(15))
            self.assertTrue(announced.wait(15), "Native tracker announce did not pass through the TCP proxy")
            self.assertTrue(extra_announced.wait(15), "Extra tracker was not announced before metadata")
            self.wait(lambda: manager._live.get(task_id, {}).get("state") == "downloading_metadata")
            status = manager.call("status", {})
            self.assertTrue(status["proxyPeers"] and status["proxyTrackers"] and status["proxyHostnames"])
            self.assertTrue(status["ssrfMitigation"] and status["validateHttpsTrackers"])
            for key in ("dhtEnabled", "lsdEnabled", "utpEnabled", "upnpEnabled", "natPmpEnabled", "listening"):
                self.assertFalse(status[key], status)
            self.assertEqual(status["listenInterfaces"], "")
            self.assertNotIn("secret", json.dumps(status))
            self.assertTrue(all(item == (b"\x02", 1, b"user", b"secret", 1) for item in requested), requested)
        finally:
            server.shutdown()
            server.server_close()
        self.wait(lambda: self.row(task_id)["error_code"] == "PROXY")
        self.assertEqual(manager._live[task_id]["state"], "paused")
        self.assertTrue(manager.call("status", {})["proxyConfigured"])


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--peer":
        peer_main(*sys.argv[2:])
    else:
        unittest.main()
