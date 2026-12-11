import random
import re
import tempfile
import unittest
from pathlib import PureWindowsPath
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from shared.engine.errors import MediaError
from shared.engine.download import Downloader
from shared.engine.filenames import candidate, clean_name, utf16_length
from shared.engine.transport import proxy_url


class SharedQualityProperties(unittest.TestCase):
    def test_equal_length_hls_segments_emit_increasing_checkpoints(self):
        rng = random.Random(72015)
        for count in [1, 2, 32] + rng.sample(range(3, 32), 8):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as directory:
                playlist = ("#EXTM3U\n#EXT-X-ENDLIST\n" + "\n".join(
                    f"#EXTINF:1,\nsegment-{index}.ts" for index in range(count)
                )).encode()
                events = []
                base = "https://media.example.invalid/playlist.m3u8"
                legal = SimpleNamespace(small=lambda *_, **__: (playlist, base))
                downloader = Downloader(legal, directory, checkpoint=events.append)
                segment = {"sha256": "a" * 64, "sizeBytes": 4096}
                with (
                    patch.object(downloader, "direct", return_value=segment) as fetch,
                    patch.object(downloader, "_join", side_effect=lambda pieces: pieces),
                ):
                    self.assertEqual(downloader.hls(base, "fixture"), [segment] * count)
                self.assertEqual(fetch.call_count, count)
                self.assertEqual([event["completedSegments"] for event in events], list(range(1, count + 1)))
                self.assertEqual({event["segmentHash"] for event in events}, {segment["sha256"]})

    def test_200_windows_publication_names(self):
        rng = random.Random(87493)
        devices = ["CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"]
        devices += [f"{prefix}{i}" for prefix in ("COM", "LPT") for i in range(1, 10)]
        symbols = 'A中😀e\u0301. /\\<>:"|?*#\x00\x1f\x7f\u202e\ud800'
        for index in range(200):
            device = rng.choice(devices)
            raw = "".join(rng.choices(symbols, k=rng.randint(150, 900)))
            suffix = rng.choice(("", ".mp4", ".zip", ".long"))
            collision = rng.randint(1, 12)
            if index % 4 == 0:
                raw, suffix, collision = device + " " * 8 + raw, ".mp4", 1
                # Leave exactly eight UTF-16 units for the stem.
                folder = PureWindowsPath("C:/") / ("d" * (240 - 3 - 1 - 8 - len(suffix)))
            else:
                folder = PureWindowsPath("C:/珍藏").joinpath(*(
                    "层" * rng.randint(5, 24) for _ in range(rng.randint(1, 25))))
                raw = rng.choice((raw, "../" + raw, device + "." + raw, " .\u202e"))
            with self.subTest(index=index):
                self.assertEqual(clean_name(clean_name(raw)), clean_name(raw))
                tail = (f" ({collision})" if collision > 1 else "") + suffix
                if 240 - utf16_length(str(folder)) - 1 - utf16_length(tail) < 8:
                    with self.assertRaises(MediaError):
                        candidate(folder, raw, suffix, collision)
                    continue
                result = candidate(folder, raw, suffix, collision)
                self.assertEqual(result.parent, folder)
                self.assertLessEqual(utf16_length(str(result)), 240)
                self.assertTrue(result.name.strip(" ."))
                self.assertFalse(result.name.endswith((" ", ".")))
                self.assertFalse(re.search(r'[<>:"/\\|?*\x00-\x1f\x7f]', result.name))
                self.assertNotIn(result.name.split(".")[0].rstrip().upper(), devices)

    def test_160_proxy_authority_and_credential_cases(self):
        rng = random.Random(9410)
        bad = ("/real-path", "?", "#", "?x=", "#fragment", "\\", "\r", "\n", "\t", "%0d",
               ":0", "/..", "@second.invalid:80")
        for index in range(80):
            scheme = rng.choice(("", "http://", "HTTPS://", "socks5://", "socks5h://"))
            host = rng.choice(("127.0.0.1", "[2001:db8::1]", "proxy.example.invalid", "localhost"))
            authority = f"{host}:{rng.randint(1, 65535)}"
            user = "name" + rng.choice(("中", "@", "/", ":", "\\", "%", " "))
            password = "pass" + rng.choice(("@?#/中", ":", " ", "%", "\\"))
            value = scheme + authority + "/" * rng.randrange(4)
            with self.subTest(index=index, valid=True):
                result = proxy_url(value, username=user, password=password)
                parsed = urlsplit(result)
                self.assertEqual(parsed.netloc.rsplit("@", 1)[1], authority)
                self.assertEqual((unquote(parsed.username), unquote(parsed.password)), (user, password))
                self.assertEqual(proxy_url(result + "//"), result)
                self.assertEqual(proxy_url(value), (scheme or "http://") + authority)
            with self.subTest(index=index, valid=False):
                extension = rng.choice(bad)
                malformed = "http://user:pass@" + authority + extension
                with self.assertRaises(MediaError):
                    proxy_url(malformed)
