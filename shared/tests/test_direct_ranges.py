import io
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from shared.engine.download import BLOCK, MIN_PARALLEL, Downloader, probe_file
from shared.engine.errors import MediaError


URL = "https://example.invalid/file.bin"
OLD = b"a" * MIN_PARALLEL
NEW = b"b" * len(OLD)
MODIFIED = "Wed, 21 Oct 2015 07:28:00 GMT"


class Response(io.BytesIO):
    def __init__(self, data, headers, status):
        super().__init__(data)
        self.url, self.status = URL, status
        self.headers = {"Content-Length": str(len(data)), **headers}


class RangeSource:
    def __init__(self, headers, *, interrupt=False, changed=None):
        self.headers = headers
        self.interrupt = interrupt
        self.changed = changed
        self.requests = []
        self.barrier = threading.Barrier(2, timeout=5)

    def open(self, url, *, headers, timeout=None):
        interval = headers.get("Range")
        self.requests.append((interval, headers.get("If-Range")))
        if not interval:
            if self.interrupt:
                # The first full GET breaks after one block. The retry sees a new file.
                self.interrupt = False
                return Response(OLD[:BLOCK], {**self.headers, "Content-Length": str(len(OLD))}, 200)
            return Response(NEW, self.headers, 200)
        first, last = interval.removeprefix("bytes=").split("-")
        start, end = int(first), int(last or len(OLD) - 1)
        result = self.headers
        if interval != "bytes=0-0":
            self.barrier.wait()  # Both part requests must actually overlap.
            if start and self.changed is not None:
                result = self.changed
        data = NEW if start and (self.interrupt or self.changed is not None) else OLD
        return Response(data[start:end + 1], {
            **result, "Content-Range": f"bytes {start}-{end}/{len(data)}",
        }, 206)


class DirectRanges(unittest.TestCase):
    def download(self, net, **options):
        with TemporaryDirectory() as work:
            result = Downloader(net, work).multi_direct(URL, "file", threads=2, max_retries=1, **options)
            return Path(result["path"]).read_bytes()

    def test_unreliable_source_restarts_whole_file_after_same_size_change(self):
        for headers in ({}, {"ETag": 'W/"old"'}, {"Last-Modified": "invalid"}):
            with self.subTest(headers=headers):
                net = RangeSource(headers, interrupt=True)
                info = probe_file(URL, net)
                self.assertTrue(info["supportsRange"])
                self.assertEqual(self.download(net, probed=info), NEW)
                self.assertFalse(info["supportsMultiThread"])
                self.assertEqual(net.requests, [("bytes=0-0", None), (None, None), (None, None)])

    def test_stale_probe_flag_cannot_enable_unsafe_ranges(self):
        net = RangeSource({}, interrupt=True)
        info = probe_file(URL, net)
        self.assertEqual(self.download(net, probed={**info, "supportsMultiThread": True}), NEW)
        self.assertEqual(net.requests[1:], [(None, None), (None, None)])

    def test_parallel_requests_use_strong_etag_or_modification_date(self):
        for headers, validator in (({"ETag": '"old"', "Last-Modified": MODIFIED}, '"old"'),
                                   ({"Last-Modified": MODIFIED}, MODIFIED),
                                   ({"ETag": 'W/"old"', "Last-Modified": MODIFIED}, MODIFIED)):
            with self.subTest(headers=headers):
                net = RangeSource(headers)
                self.assertEqual(self.download(net), OLD)
                half = len(OLD) // 2
                self.assertCountEqual(net.requests, [
                    ("bytes=0-0", None), (f"bytes=0-{half - 1}", validator),
                    (f"bytes={half}-{len(OLD) - 1}", validator),
                ])

    def test_changed_or_missing_part_validator_fails_closed(self):
        for original, changed in (({"ETag": '"old"'}, {"ETag": '"new"'}),
                                  ({"Last-Modified": MODIFIED}, {})):
            with self.subTest(original=original):
                with self.assertRaises(MediaError) as error:
                    self.download(RangeSource(original, changed=changed))
                self.assertEqual(error.exception.code, "SOURCE_CHANGED")
