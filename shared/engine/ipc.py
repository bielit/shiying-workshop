"""The host owns the work directory and executable paths. Never forward raw LAN JSON."""
import json
import sys
import threading
import time
import uuid

from .contracts import read
from .errors import MediaError


def validate(value, rule):
    for condition in rule.get("allOf",[]):
        try:
            validate(value,condition["if"])
        except MediaError:
            continue
        validate(value,condition["then"])
    if "not" in rule and isinstance(value,dict) and set(rule["not"]["required"]) <= value.keys():
        raise MediaError("PARAMETER")
    if isinstance(value,dict) and "type" not in rule:
        if set(rule.get("required",[]))-value.keys():
            raise MediaError("PARAMETER")
        for name,subrule in rule.get("properties",{}).items():
            if name in value:
                validate(value[name],subrule)
    if "enum" in rule and value not in rule["enum"]:
        raise MediaError("PARAMETER")
    if "const" in rule and value!=rule["const"]:
        raise MediaError("PARAMETER")
    if "anyOf" in rule:
        for branch in rule["anyOf"]:
            try:
                validate(value,branch)
                return
            except MediaError:
                pass
        raise MediaError("PARAMETER")
    kind = rule.get("type")
    types = {"object":dict,"array":list,"string":str,"integer":int,"boolean":bool,"null":type(None)}
    if kind in types and type(value) is not types[kind]:
        raise MediaError("PARAMETER")
    if kind=="object":
        fields = rule.get("properties",{})
        if (set(rule.get("required",[]))-value.keys()
                or rule.get("additionalProperties") is False and value.keys()-fields.keys()):
            raise MediaError("PARAMETER")
        for k,v in value.items():
            if k in fields:
                validate(v,fields[k])
    elif kind=="array":
        for item in value:
            validate(item,rule["items"])
    elif kind=="integer" and not rule.get("minimum",value)<=value<=rule.get("maximum",value):
        raise MediaError("PARAMETER")
    elif rule.get("format")=="uuid":
        try:
            uuid.UUID(value)
        except ValueError:
            raise MediaError("PARAMETER") from None


RULES = {r["properties"]["type"]["const"]:r for r in read("events.v1.schema.json")["oneOf"]}


class Channel:
    def __init__(self, sink=None):
        self.sink = sink or sys.stdout.buffer
        self.lock = threading.Lock()
        self.condition = threading.Condition()
        self.routes = {}

    def emit(self, kind, job, attempt, payload, **extra):
        event = {"type":kind,"jobId":job,"attempt":attempt,"payload":payload,**extra}
        line = (json.dumps(event,ensure_ascii=False,allow_nan=False)+"\n").encode()
        with self.lock:
            self.sink.write(line)
            self.sink.flush()

    def resolve(self, job, attempt, url, control):
        request = str(uuid.uuid4())
        key = (job,attempt,request)
        with self.condition:
            self.routes[key] = False
            try:
                self.emit("routeRequest",job,attempt,{"url":url},requestId=request)
                deadline = time.monotonic()+10
                while self.routes[key] is False:
                    control.check()
                    if time.monotonic()>=deadline:
                        raise MediaError("PAC")
                    self.condition.wait(.1)
                return self.routes[key]
            finally:
                self.routes.pop(key,None)

    def route_result(self, event):
        key = (event["jobId"],event["attempt"],event["requestId"])
        with self.condition:
            if key in self.routes:
                self.routes[key] = event["payload"]["route"]
                self.condition.notify_all()

