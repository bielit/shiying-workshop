import json
import os
import re
import time
from hashlib import file_digest
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import httpx

AUTO = "/api/auto/v1"
ACTIVE = {"queued", "running", "paused", "cancelling"}
REASONS = {"DURATION_EXCEEDED": "视频超出允许时长。", "DURATION_UNKNOWN": "无法确认视频时长。",
           "SELECTION_REQUIRED": "请发送指向单条视频的链接。", "SIZE_UNACHIEVABLE": "视频无法压到允许的大小。",
           "RATE_LIMIT": "请求太频繁，请稍后再试。", "UNAUTHORIZED": "机器人凭据需要管理员检查。"}

def handle(event, engine, send, groups, remote=False):
    group = event.get("group_id")
    if (str(group) not in groups or event.get("post_type") != "message" or event.get("message_type") != "group"
            or event.get("user_id") == event.get("self_id") or "echo" in event):
        return
    message = event["message"]
    text = (" ".join(s["data"]["text"] for s in message if s["type"] == "text") if isinstance(message, list)
            else re.sub(r"\[CQ:[^\]]*\]", " ", message))
    if not (link := re.search(r"https?://[^\s<>\[\]\"，。！？）]+", text, re.I)):
        return
    idem = uuid5(NAMESPACE_URL, f"onebot:{event['self_id']}:{group}:{event['message_id']}")
    reason = "这次未能交付视频，请稍后再试。"
    with TemporaryDirectory(prefix="shiying-qq-") as folder:
        try:
            reply = engine.post(AUTO + "/deliver", json={"url": link[0], "callerId": str(group)},
                                headers={"Idempotency-Key": str(idem)}).json()
            deadline = time.monotonic() + 180
            while reply.get("state") in ACTIVE and time.monotonic() < deadline:
                time.sleep(2)
                reply = engine.get(f"{AUTO}/jobs/{UUID(reply['jobId'])}").json()
            if reply.get("state") == "completed":
                asset = reply["result"]["assets"][0]
                path = fetch(engine, asset, Path(folder) / "video.mp4") if remote else Path(asset["localPath"])
                if path.is_absolute() and path.is_file() and asset["mime"] == "video/mp4":
                    return send(group, {"type": "video", "data": {"file": path.as_uri()}})
            error = (reply.get("error") or {}).get("code")
            reason = REASONS.get(error, "等待交付超时，请稍后再试。" if reply.get("state") in ACTIVE else reason)
        except (httpx.HTTPError, OSError, ValueError, KeyError, IndexError, TypeError):
            pass
    send(group, {"type": "text", "data": {"text": reason}})

def fetch(engine, asset, path):
    url, base = httpx.URL(asset["downloadUrl"]), engine.base_url
    if (url.userinfo or (url.scheme, url.host, url.port) != (base.scheme, base.host, base.port)
            or not url.path.startswith(AUTO + "/files/")):
        raise ValueError("unexpected download origin")
    with engine.stream("GET", url, follow_redirects=False) as response, path.open("x+b") as stream:
        response.raise_for_status()
        for chunk in response.iter_bytes(64 * 1024):
            if stream.tell() + len(chunk) > asset["sizeBytes"]:
                raise ValueError("unexpected video size")
            stream.write(chunk)
    with path.open("rb") as stream:
        if path.stat().st_size != asset["sizeBytes"] or file_digest(stream, "sha256").hexdigest() != asset["sha256"]:
            raise ValueError("video checksum mismatch")
    return path

def main():
    from websockets.sync.client import connect

    ws = os.environ["ONEBOT_WS"].rstrip("/")
    headers = {"Authorization": "Bearer " + os.environ["ONEBOT_TOKEN"]} if os.getenv("ONEBOT_TOKEN") else {}
    groups = {group.strip() for group in os.environ["ONEBOT_GROUPS"].split(",") if group.strip()}
    with (httpx.Client(base_url=os.environ["SHIYING_URL"], timeout=10, trust_env=False,
                       headers={"Authorization": "Bearer " + os.environ["SHIYING_BOT_KEY"]}) as engine,
          connect(ws + "/event", additional_headers=headers, proxy=None) as events,
          connect(ws + "/api", additional_headers=headers, proxy=None) as actions):
        def send(group, segment):
            echo = uuid4().hex
            actions.send(json.dumps({"action": "send_group_msg", "echo": echo,
                                     "params": {"group_id": group, "message": [segment]}}))
            ack = json.loads(actions.recv(timeout=30))
            if ack.get("echo") != echo or ack.get("retcode") != 0:
                raise RuntimeError("OneBot 未确认消息，检查媒体目录可见性和 OneBot 日志。")

        for raw in events:
            handle(json.loads(raw), engine, send, groups, remote=os.getenv("SHIYING_REMOTE") == "1")

if __name__ == "__main__":
    main()
