"""Three HTTP tools for a host which owns credentials, jobs, and file delivery."""
import os
from typing import Any, Literal
from uuid import UUID

import httpx

SourceType = Literal["media", "file"]
AUTO = "/api/auto/v1"


def _request(method: str, path: str, fields: dict | None = None, *, idem: str | None = None) -> dict[str, Any]:
    headers = {"Authorization": "Bearer " + os.environ["SHIYING_BOT_KEY"]}
    if idem is not None:
        headers["Idempotency-Key"] = str(UUID(idem))
    body = None if fields is None else {key: val for key, val in fields.items() if val is not None}
    url = os.environ["SHIYING_URL"].rstrip("/") + AUTO + path
    reply = httpx.request(method, url, headers=headers, json=body, timeout=20, follow_redirects=False, trust_env=False)
    return reply.json()


def inspect(url: str, *, sourceType: SourceType | None = None, callerId: str | None = None,
            waitSeconds: int | None = None) -> dict[str, Any]:
    """Probe metadata without creating a deliverable."""
    return _request("POST", "/inspect", {"url": url, "sourceType": sourceType,
                                        "callerId": callerId, "waitSeconds": waitSeconds})


def deliver(url: str, *, sourceType: SourceType | None = None, callerId: str | None = None,
            waitSeconds: int | None = None, mediaId: str | None = None, presetId: str | None = None,
            maxSizeMb: int | None = None, idempotencyKey: str | None = None) -> dict[str, Any]:
    """Request a deliverable and return the engine receipt to the host."""
    fields = {"url": url, "sourceType": sourceType, "callerId": callerId, "waitSeconds": waitSeconds,
              "mediaId": mediaId, "presetId": presetId, "maxSizeMb": maxSizeMb}
    return _request("POST", "/deliver", fields, idem=idempotencyKey)


def job(job_id: str, action: Literal["status", "cancel"] = "status") -> dict[str, Any]:
    """Get status or request cancellation for a job owned by this key."""
    path = f"/jobs/{UUID(job_id)}"
    if action == "status":
        return _request("GET", path)
    if action == "cancel":
        return _request("POST", path + "/cancel", {})
    raise ValueError("action must be status or cancel")
