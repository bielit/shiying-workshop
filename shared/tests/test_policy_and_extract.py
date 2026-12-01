import importlib.util
import io
import struct
import unittest
from http.client import HTTPMessage
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.request import Request

from shared.engine import policy
from shared.engine.errors import MediaError,describe
from shared.engine.extract import catalog,extract,youtube_dl
from shared.engine.ipc import RULES, validate
from shared.engine.transport import Transport,proxy_url


class Policy(unittest.TestCase):
    def test_x_urls(self):
        for host in policy.X_HOSTS:
            self.assertEqual(policy.normalize("https://"+host+"/author/status/213/video/2?q=1"),
                             ("https://x.com/i/web/status/213",2))
        self.assertEqual(len(policy.links("https://x.com/a/status/2 https://twitter.com/b/status/2")),1)
        other = "https://x.com.example.org/p?a=b"
        self.assertEqual(policy.normalize(other),(other,None))

    def test_manifests_and_boxes(self):
        for tag in ("KEY","SESSION-KEY"):
            for attrs in ("METHOD=AES-128","METHOD=SAMPLE-AES","URI=key"):
                with self.assertRaisesRegex(MediaError,"加密"):
                    policy.check_hls("#EXTM3U\n#EXT-X-"+tag+":"+attrs)
        policy.check_hls("#EXTM3U\n#EXT-X-KEY:METHOD=NONE")
        with self.assertRaisesRegex(MediaError,"加密"):
            policy.check_dash('<MPD xmlns="urn:test"><Period><ContentProtection/></Period></MPD>')
        def box(k,p=b""):
            return struct.pack(">I4s",len(p)+8,k)+p
        for tag in (b"enca",b"encv",b"sinf",b"pssh"):
            with self.assertRaisesRegex(MediaError,"加密"):
                policy.check_mp4(box(b"moov",box(b"stsd",bytes(8)+box(tag))))
        policy.check_mp4(box(b"mdat",b"pssh is sample data"))

    def test_cookies(self):
        text = "# Netscape HTTP Cookie File\n#HttpOnly_.twitter.com\tTRUE\t/a\tTRUE\t0\ta\tsecret\n"
        text += "x.com\tFALSE\t/\tFALSE\t0\tb\tvalue\n.evilx.com\tTRUE\t/\tFALSE\t0\tc\tvalue"
        jar = policy.parse_cookies(text,["x.com"])
        self.assertEqual(len(jar),2)
        for url,expected in [("https://mobile.twitter.com/a","a=secret"),("http://twitter.com/a",None),
                             ("https://twitter.com/b",None),("https://x.com/","b=value"),("https://cdn.x.com/",None)]:
            req = Request(url)
            jar.add_cookie_header(req)
            self.assertEqual(req.get_header("Cookie"),expected)
        with self.assertRaises(MediaError) as ctx:
            policy.parse_cookies(text+"\nsecret",["x.com"])
        err = describe(ctx.exception,"extract")
        self.assertEqual(err["line"],5)
        self.assertNotIn("secret",str(err))

    def test_proxy(self):
        for scheme in ("http","https","socks5","socks5h"):
            url = scheme+"://name:password@127.0.0.1:1080"
            self.assertEqual(proxy_url(url),url)
        self.assertEqual(proxy_url("localhost:123"),"http://localhost:123")
        for value in ("https://host","ftp://host:12","http://host:0","host:65536","host:80/path"):
            with self.assertRaises(MediaError):
                proxy_url(value)

    def test_catalog(self):
        video = {"id":"a","formats":[{"format_id":"low","url":"https://example.org/v","height":240},
                    {"format_id":"high","height":1080,"acodec":"none","url":"https://example.org/h"},
                    {"format_id":"a","vcodec":"none","language":"zh","audio_channels":2,"abr":160,
                     "format_note":"original","url":"https://example.org/a"}]}
        gif = {"id":"b","extractor_key":"Twitter","url":"https://example.org/g","acodec":"none"}
        items,_ = catalog({"entries":[video,gif,video]},2)
        self.assertEqual([i["id"] for i in items],["a","b"])
        self.assertEqual((items[0]["defaultVideo"],items[0]["defaultAudio"]),("high","a"))
        self.assertEqual((items[1]["label"],items[1]["selected"]),("动图・无声",True))
        self.assertFalse(items[0]["selected"])

    def test_ydl_call_and_absent(self):
        url = "https://twitter.com/u/status/1"
        with patch("shared.engine.extract.youtube_dl") as ydl:
            inst = ydl.return_value.__enter__.return_value
            inst.extract_info.return_value={"id":"1","url":"https://example.org/a"}
            self.assertEqual(extract(url,Transport("direct"))[0][0]["id"],"1")
            inst.extract_info.assert_called_once_with("https://x.com/i/web/status/1",download=False)
        with patch.dict("sys.modules",{"yt_dlp":None}),self.assertRaises(MediaError) as ctx:
            extract(url,Transport("direct"))
        self.assertEqual(ctx.exception.code,"EXTRACTOR")

    def test_fake_ip_policy(self):
        url = "https://x.com/"
        for address in ("198.18.0.110", "::ffff:198.18.0.110"):
            with patch("shared.engine.policy.socket.getaddrinfo",
                       return_value=[(None, None, None, None, (address, 443))]):
                self.assertEqual(policy.addresses(url), ["198.18.0.110"])
                with self.assertRaises(MediaError) as err:
                    policy.addresses(url, allow_fake_ip=False)
                self.assertEqual(err.exception.code, "DESTINATION")
        for address in ("127.0.0.1", "192.168.1.1", "10.0.0.1", "169.254.1.1",
                        "100.64.0.1", "224.0.0.1", "0.0.0.0", "::1", "fe80::1", "fec0::1", "ff02::1"):
            with self.subTest(address=address), patch("shared.engine.policy.socket.getaddrinfo",
                    return_value=[(None, None, None, None, (address, 443))]):
                with self.assertRaises(MediaError) as err:
                    policy.addresses(url)
                self.assertEqual(err.exception.code, "DESTINATION")

    def test_proxy_tunnels_original_domain_without_local_dns(self):
        url = "http://x.com/api"
        with patch("shared.engine.policy.socket.getaddrinfo", side_effect=AssertionError("local DNS")), \
                patch("shared.engine.transport.socket.create_connection") as connect, \
                patch("shared.engine.transport.http.client.HTTPResponse") as reply:
            tunnel = connect.return_value
            reply.return_value.status = 200
            conn, _, auth = Transport("manual", "http://127.0.0.1:7890")._connect(url, 5)
            self.assertIn(b"CONNECT x.com:80 HTTP/1.1\r\n", tunnel.sendall.call_args.args[0])
            self.assertFalse(auth)
            self.assertIs(conn.sock, tunnel)
            tunnel.reset_mock()
            tunnel.recv.side_effect = [b"\x05\x00", b"\x05\x00\x00\x01", bytes(6)]
            Transport("manual", "socks5://127.0.0.1:7890")._connect(url, 5)
            self.assertEqual(tunnel.sendall.call_args.args[0], b"\x05\x01\x00\x03\x05x.com\x00P")

        with patch("shared.engine.transport.socket.create_connection") as connect, \
                patch("shared.engine.policy.socket.getaddrinfo",
                      return_value=[(None, None, None, None, ("127.0.0.1", 80))]):
            for host in ("127.0.0.1", "localhost"):
                with self.assertRaises(MediaError) as err:
                    Transport("manual", "socks5://127.0.0.1:7890")._connect(f"http://{host}/", 5)
                self.assertEqual(err.exception.code, "DESTINATION")
            connect.assert_not_called()

    def test_http_error_keeps_bounded_body_and_safe_trace(self):
        url = "https://x.com/api?token=keep-this-private"
        prefix = b'{"errors":[{"message":"authorization required"}]}'
        body = prefix + b" " * (300 * 1024)
        net = Transport("direct")
        conn = MagicMock()
        response = conn.getresponse.return_value
        response.headers, response.status = HTTPMessage(), 403
        response.read.side_effect = io.BytesIO(body).read
        with patch.object(net, "_connect", return_value=(conn, False, {})):
            with self.assertRaises(HTTPError) as err:
                net.open(url)
        with err.exception as error:
            self.assertEqual(error.read(), body[:256 * 1024])
        response.read.assert_called_once_with(256 * 1024)
        response.close.assert_called_once()
        self.assertEqual(net.diagnostic(url)["trace"], ["GET x.com [direct] 403"])

    @unittest.skipUnless(importlib.util.find_spec("yt_dlp"), "需要本地 yt-dlp")
    def test_ydl_error_body_and_media_error_propagate(self):
        from yt_dlp.networking import Request as YtdRequest
        from yt_dlp.networking.exceptions import HTTPError as YtdHTTPError

        net = Transport("direct")
        url = "https://x.com/u/status/1"
        body = b'{"errors":[{"message":"Authentication required"}]}'
        error = HTTPError(url, 403, "failed", HTTPMessage(), io.BytesIO(body))
        with patch.object(net, "open", side_effect=error), youtube_dl(net) as ydl:
            with self.assertRaises(YtdHTTPError) as err:
                ydl.urlopen(YtdRequest(url))
            with err.exception.response as response:
                self.assertEqual(response.read(), body)

        expected = MediaError("DESTINATION")
        with patch.object(net, "open", side_effect=expected), self.assertRaises(MediaError) as err:
            extract(url, net)
        self.assertIs(err.exception, expected)
        self.assertEqual(describe(err.exception, "extract")["code"], "DESTINATION")

    def test_x_login_hints_and_redacted_debug(self):
        url = "https://x.com/u/status/1"
        for with_cookie, message, code in [
            (False, "No video could be found in this tweet", "X_LOGIN_HINT"),
            (False, "This tweet contains sensitive media", "X_LOGIN_HINT"),
            (True, "Authentication required", "LOGIN"),
            (True, "No video could be found in this tweet", "NO_MEDIA"),
        ]:
            with self.subTest(code=code, cookie=with_cookie), patch("shared.engine.extract.youtube_dl") as ydl:
                net = Transport("manual", "http://proxy-user:proxy-password-value@127.0.0.1:7890")
                if with_cookie:
                    text = "# Netscape HTTP Cookie File\nx.com\tFALSE\t/\tTRUE\t0\tauth_token\tcookie-value"
                    net = Transport("manual", net.manual, jar=policy.parse_cookies(text, ["x.com"]))

                def fail(*args, **kwargs):
                    logger = ydl.call_args.args[1]
                    for _ in range(26):
                        logger.warning("https://u:p@x.com/api?token=query-value")
                    logger.error("Proxy: proxy-password-value\nCookie: auth_token=cookie-value; ct0=other-cookie")
                    raise RuntimeError(message + "\nCookie: auth_token=cookie-value")

                ydl.return_value.__enter__.return_value.extract_info.side_effect = fail
                with self.assertRaises(Exception) as err:
                    extract(url, net)
                result = describe(err.exception, "extract")
                self.assertEqual(result["code"], code)
                validate(result, RULES["error"]["properties"]["payload"])
                debug = result["debug"]
                self.assertEqual((debug["host"], debug["proxyMode"], debug["hasCookies"]),
                                 ("x.com", "manual", with_cookie))
                self.assertIn(message, debug["rawSummary"])
                self.assertEqual(len(debug["trace"]), 25)
                for secret in ("cookie-value", "other-cookie", "query-value", "proxy-password-value", "u:p@"):
                    self.assertNotIn(secret, str(result))

        with patch("shared.engine.extract.youtube_dl") as ydl, self.assertRaises(MediaError) as err:
            ydl.return_value.__enter__.return_value.extract_info.return_value = None
            extract(url, Transport("direct"))
        self.assertEqual(err.exception.code, "X_LOGIN_HINT")

