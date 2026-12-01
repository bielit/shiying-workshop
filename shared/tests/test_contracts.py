import json
import os
import subprocess
import sys
import unittest
import uuid

from shared.engine.contracts import ERRORS, PRESETS, read
from shared.engine.ipc import RULES, validate
from shared.engine.errors import MediaError, describe
from urllib.error import HTTPError


class Contracts(unittest.TestCase):
    def test_manifest(self):
        manifest = read("manifest.json")
        self.assertEqual(manifest["version"],"v1")
        self.assertEqual(len(set(manifest["files"])),5)
        for filename in manifest["files"]:
            self.assertIsInstance(read(filename),dict)
        self.assertEqual(set(PRESETS),set(read("job.v1.schema.json")["properties"]["presetId"]["enum"]))
        self.assertEqual(set(ERRORS),set(RULES["error"]["properties"]["payload"]["properties"]["code"]["enum"]))
        self.assertEqual(len(set(e["number"] for e in ERRORS.values())),len(ERRORS))
        for error in ERRORS.values():
            self.assertTrue(error["action"] and error["message"])
            self.assertIs(type(error["retryable"]),bool)

    def test_events_and_lan(self):
        self.assertEqual(set(RULES),set("start routeResult pause cancel ready routeRequest metadata progress checkpoint error done".split()))
        api = read("lan-v1.openapi.json")
        self.assertEqual(len(api["paths"]),7)
        self.assertEqual(api["paths"]["/pair"]["post"]["security"],[])
        push = api["paths"]["/jobs"]["post"]["requestBody"]["content"]["application/json"]["schema"]
        self.assertFalse(push["additionalProperties"])
        self.assertEqual(push["properties"]["urls"]["maxItems"],100)
        self.assertIn("206",api["paths"]["/assets/{id}/content"]["get"]["responses"])

    def test_errors(self):
        for status,code in [(403,"FORBIDDEN"),(407,"PROXY_AUTH"),(429,"RATE_LIMIT"),(503,"SERVER")]:
            exc = HTTPError("https://example.org",status,"secret",{"Retry-After":"12"},None)
            err = describe(exc,"download")
            self.assertEqual(err["code"],code)
            self.assertNotIn("secret",str(err))
            if status==429:
                self.assertEqual(err["retryAfter"],"12")

    def test_worker_jsonl(self):
        job = str(uuid.uuid4())
        event = {"jobId":job,"attempt":1,"type":"start","payload":{"operation":"convert_local",
                 "workDir":".","input":"missing.input"}}
        result = subprocess.run([sys.executable,"-B","-m","shared.engine.worker"],
                                input=(json.dumps(event)+"\n").encode(),capture_output=True,timeout=8)
        self.assertEqual(result.returncode,0,result.stderr)
        ready,err = map(json.loads,result.stdout.splitlines())
        validate(ready,RULES["ready"])
        validate(err,RULES["error"])
        self.assertEqual((err["jobId"],err["payload"]["code"]),(job,"MISSING_FILE"))
        self.assertEqual(err["payload"]["debug"]["stage"], "probe")
        self.assertEqual(err["payload"]["debug"]["rawType"], "MediaError")

