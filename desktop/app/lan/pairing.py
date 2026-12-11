import hashlib
import hmac
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

from ..repository import uid, utc


class ApiError(Exception):
    def __init__(self, status, code, message):
        self.status, self.code, self.message = status, code, message
        super().__init__(message)


class Pairing:
    def __init__(self, repo, seal=lambda value: value, unseal=lambda value: value, clock=time.monotonic):
        self.repo, self.seal, self.unseal, self.clock = repo, seal, unseal, clock
        self.lock = threading.RLock()
        self.code, self.deadline, self.attempts = None, 0, 0

    def issue(self):
        with self.lock:
            self.code = f"{secrets.randbelow(1_000_000):06d}"
            self.deadline, self.attempts = self.clock() + 120, 0
            return self.code, self.deadline

    def reset(self):
        with self.lock:
            self.code, self.deadline, self.attempts = None, 0, 0

    def pair(self, code, name):
        if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code) or \
                not isinstance(name, str) or not 1 <= len(name.strip()) <= 80 or \
                any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
            raise ApiError(422, "PARAMETER", "请输入六位配对码和手机名称。")
        with self.lock:
            if self.attempts >= 5 and self.clock() < self.deadline:
                raise ApiError(429, "RATE_LIMIT", "试错次数已用完，请在电脑上重新显示配对码。")
            if not self.code or self.clock() >= self.deadline:
                raise ApiError(403, "PAIR_EXPIRED", "配对码已失效，请在电脑上重新显示。")
            self.attempts += 1
            if not hmac.compare_digest(code, self.code):
                if self.attempts == 5:
                    raise ApiError(429, "RATE_LIMIT", "试错次数已用完，请在电脑上重新显示配对码。")
                raise ApiError(403, "PAIR_CODE", "配对码不正确。")
            token = secrets.token_urlsafe(32)
            hashed = hashlib.sha256(token.encode("ascii")).digest()
            # Index only a second hash. Preserve the token digest under DPAPI on Windows.
            key = hashlib.sha256(hashed).hexdigest()
            expires = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(timespec="milliseconds")
            device = uid()
            with self.repo.write() as db:
                db.execute("INSERT INTO devices(id,name,token_key,digest,expires) VALUES (?,?,?,?,?)",
                           (device, name.strip(), key, self.seal(hashed), expires))
            self.reset()
            return {"deviceId": device, "token": token, "expiresAt": expires, "apiVersion": "v1"}

    def authenticate(self, authorization):
        if isinstance(authorization, str) and re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", authorization):
            hashed = hashlib.sha256(authorization[7:].encode("ascii")).digest()
            key = hashlib.sha256(hashed).hexdigest()
            row = self.repo.one("SELECT * FROM devices WHERE token_key=? AND revoked IS NULL AND expires>?",
                                (key, utc()))
            if row and hmac.compare_digest(hashed, self.unseal(row["digest"])):
                return row["id"]
        raise ApiError(401, "UNAUTHORIZED", "手机连接已失效，请重新配对。")

    def revoke(self, device):
        with self.repo.write() as db:
            db.execute("UPDATE devices SET revoked=? WHERE id=? AND revoked IS NULL", (utc(), device))

    def devices(self, *, now=None):
        return self.repo.rows("SELECT id,name,expires FROM devices WHERE revoked IS NULL AND expires>? ORDER BY name",
                              (utc() if now is None else now,))
