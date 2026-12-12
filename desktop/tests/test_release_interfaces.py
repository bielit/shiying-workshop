import base64
import hashlib
import importlib.util
import inspect
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path, PurePosixPath
from types import ModuleType
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname
from uuid import NAMESPACE_URL, uuid4, uuid5
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

import httpx

from shared.engine.runtime_paths import SOURCE_ROOT, read_product_version


def load_example(folder, name):
    path = SOURCE_ROOT / "integrations" / folder / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ReleaseInterfaces(unittest.TestCase):
    def test_product_version_chain(self):
        product = json.loads((SOURCE_ROOT / "version.json").read_bytes())
        self.assertEqual(read_product_version(), product)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "version.json"
            with patch("shared.engine.runtime_paths.bundled", return_value=path) as bundled:
                with self.assertRaises(FileNotFoundError):
                    read_product_version()
                for code in (True, 0, -1, 1.5, "2"):
                    path.write_text(json.dumps(product | {"versionCode": code}), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        read_product_version()
                path.write_text(json.dumps({"version": "8.7.6", "versionCode": 876}), encoding="utf-8")
                self.assertEqual(read_product_version(), {"version": "8.7.6", "versionCode": 876})
                bundled.assert_called_with("version.json")
        for file in ("desktop/scripts/package-win.ps1", "android/app/build.gradle.kts",
                     "android/scripts/build.ps1", "android/scripts/verify-apk.ps1"):
            with self.subTest(file=file):
                self.assertIn("version.json", (SOURCE_ROOT / file).read_text(encoding="utf-8-sig"))
        self.assertIn("BuildConfig.VERSION_NAME", (SOURCE_ROOT / "android/app/src/main/java/cn/shiying/workshop/"
                                                         "ui/SettingsScreen.kt").read_text(encoding="utf-8"))

    def test_android_min_sdk_matches_apk_verifier(self):
        gradle = (SOURCE_ROOT / "android/app/build.gradle.kts").read_text(encoding="utf-8")
        verifier = (SOURCE_ROOT / "android/scripts/verify-apk.ps1").read_text(encoding="utf-8-sig")
        self.assertRegex(gradle, r"(?m)^\s*minSdk\s*=\s*33\s*$")
        self.assertIn("Add-Check '最低 Android API 33' ($report.minSdk -eq '33')", verifier)

    def test_portable_whitelist_and_launcher(self):
        script = SOURCE_ROOT / "desktop/scripts/package-win.ps1"
        content = script.read_text(encoding="utf-8-sig")
        launcher = SOURCE_ROOT / "desktop/scripts/启动无界面引擎.cmd"
        self.assertEqual(launcher.read_bytes().decode("utf-8").splitlines(), [
            "@echo off", "chcp 65001 >nul", 'start "" "%~dp0直存.exe" --headless'])
        literal = re.search(r"(?m)^    \$allowed = @\(([^\r\n]*)\)$", content)
        self.assertIsNotNone(literal)
        self.assertEqual(set(literal[1].replace("$Launcher", f"'{launcher.name}'").replace(
            '"$Name.exe"', "'直存.exe'").replace("'", "").split(", ")),
            {"直存.exe", "_internal", launcher.name, "使用指南.txt", "LICENSE"})
        if os.name == "nt":
            with tempfile.TemporaryDirectory() as directory:
                env = os.environ | {"SHIYING_RELEASE_SCRIPT": str(script), "SHIYING_RELEASE_FIXTURE": directory,
                                    "SHIYING_RELEASE_NAME": "直存", "SHIYING_RELEASE_LAUNCHER": launcher.name,
                                    "SHIYING_RELEASE_GUIDE": "使用指南.txt"}
                command = r"""
$ErrorActionPreference = 'Stop'
$ast = [Management.Automation.Language.Parser]::ParseFile($env:SHIYING_RELEASE_SCRIPT, [ref]$null, [ref]$null)
$rule = $ast.Find({param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Assert-Package'}, $true)
Invoke-Expression $rule.Extent.Text
$Name = $env:SHIYING_RELEASE_NAME
$Launcher = $env:SHIYING_RELEASE_LAUNCHER
$root = $env:SHIYING_RELEASE_FIXTURE
$inner = (New-Item -Path (Join-Path $root '_internal') -ItemType Directory).FullName
foreach ($file in @("$Name.exe", $Launcher, $env:SHIYING_RELEASE_GUIDE, 'LICENSE')) {
    [IO.File]::WriteAllText((Join-Path $root $file), '')
}
Assert-Package $root
foreach ($entry in @((Join-Path $root 'unexpected.txt'), (Join-Path $inner 'data'),
                    (Join-Path $inner 'secrets'), (Join-Path $inner 'queue.sqlite3'),
                    (Join-Path $inner 'session-cookies.txt'), (Join-Path $inner 'release.jks'))) {
    [IO.File]::WriteAllText($entry, '')
    $rejected = $false
    try { Assert-Package $root } catch { $rejected = $true }
    Remove-Item -LiteralPath $entry
    if (!$rejected) { throw "Forbidden package entry accepted: $entry" }
}
"""
                encoded = base64.b64encode(command.encode("utf-16-le")).decode("ascii")
                result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                                        env=env, capture_output=True, timeout=25)
                self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))

    def test_dual_windows_flavors(self):
        script = SOURCE_ROOT / "desktop/scripts/package-win.ps1"
        self.assertTrue(script.read_bytes().startswith(b"\xef\xbb\xbf"))
        content = script.read_text(encoding="utf-8-sig")
        self.assertIn("[ValidateSet('both', 'lite', 'full')] [string]$Flavor = 'both'", content)
        self.assertIn("Zhicun-v$Version-$edition.zip", content)
        self.assertIn("compresslevel=9", content)
        self.assertEqual(content.count("'-m', 'PyInstaller', '--distpath'"), 1)
        for module in ("PIL", "Pillow", "setuptools", "pkg_resources"):
            self.assertIn(f"'{module}'", content)
        product = read_product_version()
        version = product["version"]
        top = f"直存-v{version}"
        tools = {"ffmpeg.exe", "ffprobe.exe"}
        common = {"直存.exe", "_internal", "启动无界面引擎.cmd", "使用指南.txt", "LICENSE"}
        archives = SOURCE_ROOT / "desktop/.local/dist"
        for flavor in ("lite", "full"):
            archive = archives / f"Zhicun-v{version}-{flavor}.zip"
            if not archive.is_file():
                continue  # The source suite also runs before packaging.
            with self.subTest(flavor=flavor), ZipFile(archive) as zipped:
                paths = {PurePosixPath(name) for name in zipped.namelist()}
                self.assertEqual({path.parts[0] for path in paths}, {top})
                self.assertEqual({path.parts[1] for path in paths if len(path.parts) > 1}, common)
                found = {path for path in paths if path.name in tools}
                self.assertEqual(found, {PurePosixPath(top, "_internal", "bin", name)
                                         for name in tools} if flavor == "full" else set())
                self.assertEqual(json.loads(zipped.read(f"{top}/_internal/version.json")), product)
                for asset in ("ui/app_icon.ico", "ui/app_icon.png", "ui/tray_light.png", "ui/tray_dark.png",
                              "web_admin/logo.png", "web_admin/favicon.png"):
                    self.assertIn(PurePosixPath(top, "_internal", "desktop/app", asset), paths)
                self.assertEqual(zipped.getinfo(f"{top}/直存.exe").compress_type, ZIP_DEFLATED)

    def test_web_admin_bundle_size(self):
        folder = SOURCE_ROOT / "desktop/app/web_admin"
        names = {"index.html", "admin.css", "admin.js", "logo.png", "favicon.png"}
        self.assertEqual({path.name for path in folder.iterdir() if path.is_file()}, names)
        self.assertLessEqual(sum((folder / name).stat().st_size for name in names), 100 * 1024)

    def test_three_agent_tools_and_http_mapping(self):
        tools = load_example("agent-tool-example", "tools")
        definitions = json.loads((Path(tools.__file__).parent / "tools.json").read_bytes())
        self.assertEqual([item["name"] for item in definitions], ["inspect", "deliver", "job"])
        for item in definitions:
            schema = item["parameters"]
            params = inspect.signature(getattr(tools, item["name"])).parameters
            self.assertEqual(set(schema["properties"]), set(params))
            self.assertEqual(set(schema["required"]), {name for name, p in params.items() if p.default is p.empty})
            self.assertFalse(schema["additionalProperties"])
        url, job_id, idem = "https://videos.example/watch", str(uuid4()), str(uuid4())
        env = {"SHIYING_URL": "https://engine.example/", "SHIYING_BOT_KEY": "test-engine-key"}
        expected = {"jobId": job_id, "state": "queued"}
        with patch.dict(os.environ, env), patch.object(tools.httpx, "request", return_value=httpx.Response(202, json=expected)) as request:
            self.assertEqual(tools.inspect(url, sourceType="file", waitSeconds=0), expected)
            self.assertEqual(tools.deliver(url, mediaId="cut", presetId="mp4_chat", maxSizeMb=25,
                                           callerId="team", idempotencyKey=idem), expected)
            self.assertEqual(tools.job(job_id), expected)
            self.assertEqual(tools.job(job_id, action="cancel"), expected)
            with self.assertRaises(ValueError):
                tools.job(job_id, action="remove")
        calls = [(call.args, call.kwargs["json"], call.kwargs["headers"]) for call in request.call_args_list]
        root = "https://engine.example/api/auto/v1"
        bearer = {"Authorization": "Bearer test-engine-key"}
        self.assertEqual(calls, [
            (("POST", root + "/inspect"), {"url": url, "sourceType": "file", "waitSeconds": 0}, bearer),
            (("POST", root + "/deliver"), {"url": url, "mediaId": "cut", "presetId": "mp4_chat",
                                         "maxSizeMb": 25, "callerId": "team"}, bearer | {"Idempotency-Key": idem}),
            (("GET", root + f"/jobs/{job_id}"), None, bearer),
            (("POST", root + f"/jobs/{job_id}/cancel"), {}, bearer),
        ])

    def onebot_round_trip(self, *, remote, problem=None):
        bot = load_example("qq-bot-example", "bot")
        clip, order = b"synthetic video body", str(uuid4())
        key, token = "private-engine-key", "onebot-only-token"
        engine_origin = "https://engine.example"
        signed_path = bot.AUTO + f"/files/{uuid4()}"
        private_url = ("https://other.example" if problem == "origin" else engine_origin) + signed_path + "?sig=private-link-signature"
        submitted = "https://videos.example/watch/42"
        event = {"post_type": "message", "message_type": "group", "group_id": 42, "self_id": 101, "user_id": 7,
                 "message_id": 99, "message": [{"type": "text", "data": {"text": "短片 " + submitted}}]}
        requests, sent, files = [], [], []
        with tempfile.TemporaryDirectory(prefix="onebot media ") as directory:
            source = Path(directory) / "engine-only.mp4"
            if not remote:
                source.write_bytes(clip)
            asset = {"localPath": str(source), "downloadUrl": private_url, "mime": "video/mp4",
                     "sizeBytes": len(clip) + int(problem == "size"),
                     "sha256": "0" * 64 if problem == "digest" else hashlib.sha256(clip).hexdigest()}

            def http(request):
                requests.append(request)
                self.assertEqual(str(request.url.copy_with(path="/", query=None)), engine_origin + "/")
                self.assertEqual(request.headers["authorization"], "Bearer " + key)
                if request.url.path == bot.AUTO + "/deliver":
                    self.assertEqual(request.method, "POST")
                    self.assertEqual(json.loads(request.content), {"url": submitted, "callerId": "42"})
                    self.assertEqual(request.headers["idempotency-key"], str(uuid5(NAMESPACE_URL, "onebot:101:42:99")))
                    return httpx.Response(202, json={"jobId": order, "state": "queued"})
                if request.url.path == bot.AUTO + f"/jobs/{order}":
                    if problem == "rejected":
                        return httpx.Response(200, json={"state": "rejected", "error": {
                            "code": "DURATION_EXCEEDED", "message": key + private_url + str(source)}})
                    return httpx.Response(200, json={"state": "completed", "result": {"assets": [asset]}})
                self.assertEqual(request.url.path, signed_path)
                if problem == "redirect":
                    return httpx.Response(302, headers={"Location": "https://other.example/media"})
                return httpx.Response(200, content=clip)

            class Socket:
                def __enter__(self):
                    return self

                def __exit__(self, *_):
                    pass

                def __iter__(self):
                    events = (event | {"group_id": 2}, event | {"user_id": 101}, event | {"echo": "other"},
                              event | {"message": "[CQ:image,file=https://example.test/hidden]"}, event)
                    return iter(map(json.dumps, events))

                def send(socket, raw):
                    for private in (key, token, private_url, "private-link-signature", submitted):
                        self.assertNotIn(private, raw)
                    action = json.loads(raw)
                    sent.append(action)
                    segment, = action["params"]["message"]
                    if segment["type"] == "video":
                        uri = urlsplit(segment["data"]["file"])
                        self.assertEqual((uri.scheme, uri.netloc, uri.query), ("file", "", ""))
                        path = Path(url2pathname(uri.path) if os.name == "nt" else unquote(uri.path))
                        self.assertEqual(path.read_bytes(), clip)
                        files.append(path)

                def recv(self, timeout):
                    return json.dumps({"echo": sent[-1]["echo"], "retcode": 0})

            def connect(url, *, additional_headers, proxy):
                self.assertIn(url, ("ws://onebot.example/event", "ws://onebot.example/api"))
                self.assertEqual(additional_headers, {"Authorization": "Bearer " + token})
                self.assertIsNone(proxy)
                return Socket()

            ws = ModuleType("websockets.sync.client")
            ws.connect = connect
            env = {"ONEBOT_WS": "ws://onebot.example", "ONEBOT_TOKEN": token, "ONEBOT_GROUPS": "42",
                   "SHIYING_URL": engine_origin, "SHIYING_BOT_KEY": key, "SHIYING_REMOTE": str(int(remote))}
            client = httpx.Client
            with patch.dict(os.environ, env), patch.dict(sys.modules, {ws.__name__: ws}), patch.object(
                bot.httpx, "Client", side_effect=lambda **kwargs: client(transport=httpx.MockTransport(http), **kwargs)
            ), patch.object(bot.time, "sleep"):
                bot.main()
            action, = sent
            self.assertEqual((action["action"], action["params"]["group_id"]), ("send_group_msg", 42))
            self.assertEqual(len(requests), 2 + int(remote and problem not in {"origin", "rejected"}))
            segment, = action["params"]["message"]
            if problem:
                self.assertEqual(segment["type"], "text")
                self.assertNotIn(str(source), segment["data"]["text"])
                if problem == "rejected":
                    self.assertIn("时长", segment["data"]["text"])
                self.assertFalse(files)
            else:
                self.assertEqual(segment["type"], "video")
                path, = files
                self.assertEqual(path.exists(), not remote)
                if not remote:
                    self.assertEqual(path, source)
                else:
                    self.assertNotEqual(path, source)

    def test_onebot_same_machine(self):
        self.onebot_round_trip(remote=False)

    def test_onebot_remote_verified_and_cleaned(self):
        self.onebot_round_trip(remote=True)

    def test_onebot_remote_rejects_bad_origin_redirect_and_checksum(self):
        for problem in ("origin", "redirect", "digest", "size", "rejected"):
            with self.subTest(problem=problem):
                self.onebot_round_trip(remote=True, problem=problem)


if __name__ == "__main__":
    unittest.main()
