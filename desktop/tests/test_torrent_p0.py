import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo

from desktop.app import torrent_runtime
from shared.engine import runtime_paths


PROJECT = Path(__file__).resolve().parents[2]
WHEEL = PROJECT / "desktop" / ".local" / "cache" / torrent_runtime.WHEEL_FILENAME


class TorrentP0Tests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="拾影磁力 P0 ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.extension = self.root / "extensions" / "torrent" / torrent_runtime.VERSION

    def call_worker(self, *args):
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        env["SHIYING_TORRENT_EXT_DIR"] = str(self.root / "ignored override")
        command = [sys.executable, "-B", "-m", "desktop.app.main", *args, "--data-dir", str(self.root)]
        try:
            return subprocess.run(command, cwd=PROJECT, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                  encoding="utf-8", timeout=30)
        except subprocess.TimeoutExpired as exc:
            self.fail(f"Torrent worker exceeded 30 seconds\nstdout: {exc.stdout!r}\nstderr: {exc.stderr!r}")

    @unittest.skipUnless(os.name == "nt" and WHEEL.is_file(), "Windows libtorrent wheel is not cached")
    def test_offline_worker_with_official_wheel(self):
        torrent_runtime.extract_wheel(WHEEL, self.extension)
        self.assertEqual({path.name for path in self.extension.iterdir()}, {"libtorrent"})
        result = self.call_worker("--torrent-worker", "--self-test")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(len(result.stdout.splitlines()), 1)
        data = json.loads(result.stdout)
        self.assertIs(data["ok"], True)
        self.assertTrue(data["version"].startswith("2.1."))
        self.assertEqual(data["files"], [
            {"index": 0, "path": "dir/alpha.bin", "size": 16384},
            {"index": 1, "path": "dir/beta.bin", "size": 16384},
        ])
        self.assertEqual(data["filePriorities"], [0, 4])
        self.assertIs(data["qtLoaded"], False)
        self.assertEqual(Path(data["pydPath"]), self.extension / torrent_runtime.PYD_MEMBER)
        msvcp = Path(data["msvcpPath"])
        self.assertTrue(msvcp.is_absolute() and msvcp.is_file())
        self.assertEqual(msvcp.name.lower(), "msvcp140.dll")
        self.assertEqual(list((self.root / "torrents_selftest").iterdir()), [])

    def test_frozen_msvcp_candidates_are_relative_to_internal(self):
        internal = self.root / "_internal"
        (self.root / torrent_runtime.MSVCP_NAME).touch()
        with (patch.object(sys, "frozen", True, create=True),
              patch.multiple(runtime_paths, FROZEN=True, APP_DIR=self.root, BUNDLE_DIR=internal),
              patch.object(torrent_runtime, "BUNDLE_DIR", internal)):
            with self.assertRaisesRegex(FileNotFoundError, "application bundle"):
                torrent_runtime._msvcp_path(None)
            for parent in (internal, internal / "PySide6", internal / "shiboken6"):
                parent.mkdir(parents=True, exist_ok=True)
                candidate = parent / torrent_runtime.MSVCP_NAME
                candidate.touch()
                self.assertEqual(torrent_runtime._msvcp_path(None), candidate)

    def test_rejects_tampered_digest(self):
        wheel = self.root / torrent_runtime.WHEEL_FILENAME
        wheel.write_bytes(b"\0" * torrent_runtime.WHEEL_SIZE)
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            torrent_runtime.extract_wheel(wheel, self.extension)
        self.assertFalse(self.extension.exists())

    def test_rejects_unsafe_members_even_with_matching_digest(self):
        for name, mode, attributes, diagnostic in (
            ("libtorrent/../../escaped.pyd", stat.S_IFREG, 0, "Unsafe wheel member path"),
            ("/libtorrent/absolute.pyd", stat.S_IFREG, 0, "Unsafe wheel member path"),
            ("libtorrent\\backslash.pyd", stat.S_IFREG, 0, "Unsafe wheel member path"),
            ("libtorrent/link.pyd", stat.S_IFLNK, 0, "not a regular file"),
            ("libtorrent/reparse.pyd", stat.S_IFREG, stat.FILE_ATTRIBUTE_REPARSE_POINT, "not a regular file"),
        ):
            with self.subTest(name=name):
                wheel = self.root / "fixture.whl"
                with ZipFile(wheel, "w") as archive:
                    archive.writestr(torrent_runtime.PYD_MEMBER, b"native module fixture")
                    member = ZipInfo(name)
                    member.filename = name  # ZipInfo otherwise normalizes backslashes on Windows.
                    member.external_attr = (mode << 16) | attributes
                    archive.writestr(member, b"unsafe member")
                data = wheel.read_bytes()
                with patch.multiple(torrent_runtime, WHEEL_SIZE=len(data),
                                    WHEEL_SHA256=hashlib.sha256(data).hexdigest()):
                    with self.assertRaisesRegex(ValueError, diagnostic):
                        torrent_runtime.extract_wheel(wheel, self.extension)
                self.assertFalse(self.extension.exists())
                self.assertFalse((self.root / "extensions" / "torrent" / "escaped.pyd").exists())

    def test_rejects_self_test_without_torrent_worker(self):
        result = self.call_worker("--self-test")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("--self-test requires --torrent-worker", result.stderr)

    def test_rejects_conflicting_torrent_worker_options(self):
        for args in (("--web-admin",), ("--local-probe",), ("--life-fd", "0"), ("--worker",)):
            with self.subTest(args=args):
                result = self.call_worker("--torrent-worker", *args)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn("error:", result.stderr)

    def test_torrent_worker_without_self_test_reports_missing_extension(self):
        result = self.call_worker("--torrent-worker")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("TORRENT_WORKER_START_FAILED", result.stderr)


if __name__ == "__main__":
    unittest.main()
