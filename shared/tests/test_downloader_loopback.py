import hashlib
import re
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from shared.engine.download import BLOCK, Control, Downloader
from shared.engine.errors import MediaError
from shared.engine.transport import Transport

DATA = bytes(range(256))*1000
NEW = DATA[::-1]


class Site(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def do_GET(self):
        site = self.server
        site.hits.append((self.path,self.headers.get("Range"),self.headers.get("If-Range")))
        data,code,headers = DATA,200,{}
        if self.path=="/master":
            data = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=10\nplain\n"
        elif self.path=="/plain":
            data = b"#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:7\n#EXTINF:2,\none\n#EXTINF:2,\ntwo\n#EXT-X-ENDLIST\n"
        elif self.path=="/locked":
            data = b'#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="/key"\n#EXTINF:2,\none\n#EXT-X-ENDLIST\n'
        elif self.path in ("/one","/two"):
            data = self.path.encode()*8
        elif self.path=="/redirect":
            code,headers = 302,{"Location":"/file"}
        else:
            if site.mode in ("replace","416"):
                data = NEW
            headers["ETag"] = '"old"' if data is DATA else '"new"'
            if self.headers.get("Range"):
                offset = int(re.search(r"\d+",self.headers["Range"])[0])
                if site.mode=="416":
                    code,data = 416,b""
                elif site.mode=="resume":
                    code = 206
                    headers["Content-Range"] = f"bytes {offset}-{len(data)-1}/{len(data)}"
                    data = data[offset:]
        self.send_response(code)
        self.send_header("Content-Length",str(len(data)))
        for k,v in headers.items():
            self.send_header(k,v)
        self.end_headers()
        try:
            self.wfile.write(data)
        except (ConnectionError,OSError):
            pass


class Loopback(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = ThreadingHTTPServer(("127.0.0.1",0),Site)
        cls.url = f"http://127.0.0.1:{cls.site.server_port}"
        cls.thread = threading.Thread(target=cls.site.serve_forever,daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.site.shutdown()
        cls.thread.join()
        cls.site.server_close()

    def setUp(self):
        self.site.mode,self.site.hits = "resume",[]
        self.tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.net = Transport("direct",allow_loopback=True)
        self.dl = Downloader(self.net,self.root)

    def test_direct_and_completed_reuse(self):
        result = self.dl.direct(self.url+"/redirect","v")
        self.assertEqual(result["sha256"],hashlib.sha256(DATA).hexdigest())
        self.assertEqual(result["sizeBytes"],len(DATA))
        self.assertEqual(self.dl.direct(self.url+"/redirect","v"),result)
        self.assertEqual(len(self.site.hits),2)

    def paused(self):
        c = Control()
        d = Downloader(self.net,self.root,c,lambda e:c.stop())
        with self.assertRaisesRegex(MediaError,"暂停"):
            d.direct(self.url+"/file","v")
        old = next(self.root.glob("*.part"))
        self.assertEqual(old.stat().st_size,BLOCK)
        return old

    def test_resume(self):
        old = self.paused()
        result = self.dl.direct(self.url+"/file","v")
        self.assertEqual(Path(result["path"]),old)
        self.assertEqual(old.read_bytes(),DATA)
        self.assertEqual(self.site.hits[-1],("/file",f"bytes={BLOCK}-",'"old"'))

    def restart(self,mode):
        old = self.paused()
        self.site.mode = mode
        result = self.dl.direct(self.url+"/file","v")
        self.assertEqual(old.read_bytes(),DATA[:BLOCK])
        self.assertEqual(Path(result["path"]).read_bytes(),NEW)
        self.assertNotEqual(Path(result["path"]),old)

    def test_changed_200(self):
        self.restart("replace")

    def test_changed_416(self):
        self.restart("416")

    def test_hls(self):
        result = self.dl.hls(self.url+"/master","video")
        expected = b"/one"*8+b"/two"*8
        self.assertEqual(Path(result["path"]).read_bytes(),expected)
        self.dl.hls(self.url+"/master","video")
        self.assertEqual(sum(p=="/one" for p,*_ in self.site.hits),1)

    def test_encrypted_zero_key_requests(self):
        with self.assertRaisesRegex(MediaError,"加密"):
            self.dl.hls(self.url+"/locked","v")
        self.assertEqual([p for p,*_ in self.site.hits],["/locked"])

    def test_connection(self):
        result = self.net.test_connection(self.url+"/plain")
        self.assertEqual((result["successes"],result["statuses"]),(3,[200]*3))
        self.assertIsNotNone(result["medianMs"])

    def test_remote_protection(self):
        with self.assertRaisesRegex(MediaError,"不允许"):
            Transport("direct",allow_loopback=True,remote=True).open(self.url)
        self.assertFalse(self.site.hits)

