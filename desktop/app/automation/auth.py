"""Administrator credentials, robot keys and signed temporary file grants."""
import base64
import hashlib
import hmac
import math
import re
import secrets
import time
from dataclasses import dataclass
from threading import RLock

from ..repository import Conflict, dump, uid
from .store import instant

SCRYPT = {"n": 32768, "r": 8, "p": 1}
COOKIE = "shiying_admin"
PREFIXES = {"admin": "sy_admin", "bot": "sy_bot"}
TOKEN = re.compile(r"(sy_admin|sy_bot)\.([0-9a-f]{24})\.([A-Za-z0-9_-]{43})")
LOGIN_COOLDOWN = 300
LOGIN_RECORD_TTL = 3600


class AccessError(Exception):
    def __init__(self, status, code, retry=None):
        self.status, self.code, self.retry = status, code, retry


def strong_password(value):
    if (not isinstance(value, str) or not 16 <= len(value) <= 256
            or not value.strip() or len(set(value.casefold())) < 8
            or any(ord(ch) < 32 or 0xD800 <= ord(ch) <= 0xDFFF for ch in value)
            or re.fullmatch(r"(?:password|admin|qwerty|1234567890|拾影)[\d!@#$%._-]*", value, re.I)
            or value.casefold() in "abcdefghijklmnopqrstuvwxyz" * 10
            or value.casefold() in "zyxwvutsrqponmlkjihgfedcba" * 10):
        raise ValueError("管理员口令至少须有 16 个字符，请使用难以猜测的长口令。")
    return value


def digest_password(value, salt):
    return hashlib.scrypt(value.encode("utf-8"), salt=salt, dklen=32, maxmem=64 * 1024 * 1024, **SCRYPT)


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


@dataclass(frozen=True)
class Key:
    id: str
    epoch: int
    kind: str


@dataclass
class Session:
    csrf: str
    issued: float
    seen: float


class AutoAuth:
    def __init__(self, repo, clock=time.time):
        self.repo, self.clock = repo, clock
        self.lock = RLock()
        self.sessions = {}
        self.keys = {}
        self.next_prune = 0

    def prune_login_limits(self):
        with self.lock:
            now = self.clock()
            if now < self.next_prune:
                return
            self.next_prune = now + 60
            with self.repo.write() as db:
                db.execute("""DELETE FROM auto_login_limits
                    WHERE locked_until<=? AND last_failure_at<=?""",
                           (now - LOGIN_RECORD_TTL, now - LOGIN_RECORD_TTL))

    def _secret(self, name):
        with self.repo.lock:
            if name not in self.keys:
                with self.repo.write() as db:
                    row = db.execute("SELECT digest FROM auto_security WHERE id=?", (name,)).fetchone()
                    if row:
                        key = bytes.fromhex(self.repo.unseal(row["digest"]))
                        if len(key) != 32:
                            raise ValueError("自动化密钥存储已损坏。")
                    else:
                        key = secrets.token_bytes(32)
                        db.execute("INSERT INTO auto_security(id,digest) VALUES (?,?)", (name, self.repo.seal(key.hex())))
                self.keys[name] = key
            return self.keys[name]

    def prepare_listener(self):
        self._secret("key_digest")
        self._secret("file_signing")

    def _mac(self, domain, *fields, file=False):
        key = self._secret("file_signing" if file else "key_digest")
        return hmac.digest(key, dump([domain, *fields]).encode(), "sha256")

    def _password(self):
        row = self.repo.one("SELECT digest,salt,params FROM auto_security WHERE id='admin_password'")
        if (row and row["params"] == dump(SCRYPT) and isinstance(row["salt"], bytes)
                and len(row["salt"]) == 16 and isinstance(row["digest"], bytes) and len(row["digest"]) == 32):
            return row
        return None

    @staticmethod
    def _view(row):
        return {"id": row["id"], "note": row["name"], "mask": "••••" + row["last4"],
                "createdAt": instant(row["created_at"]), "revokedAt": instant(row["revoked_at"]),
                "revoked": row["revoked_at"] is not None}

    def credentials(self):
        with self.repo.lock:
            row = self.repo.one("""SELECT * FROM auto_keys WHERE kind='admin' AND revoked_at IS NULL
                AND length(digest)=32 AND length(lookup_id)=24 AND length(last4)=4""")
            return {"passwordSet": self._password() is not None, "adminKey": self._view(row) if row else None}

    def rotate_admin(self, password=None, rotate_key=False):
        if type(rotate_key) is not bool or password is None and not rotate_key:
            raise ValueError("请选择要更新的管理员凭据。")
        passwd = None
        if password is not None:
            salt = secrets.token_bytes(16)
            passwd = (digest_password(strong_password(password), salt), salt, dump(SCRYPT))
        if rotate_key:
            self._secret("key_digest")
        with self.lock, self.repo.write() as db:
            if passwd:
                db.execute("""INSERT INTO auto_security(id,digest,salt,params,epoch) VALUES ('admin_password',?,?,?,1)
                    ON CONFLICT(id) DO UPDATE SET digest=excluded.digest,salt=excluded.salt,params=excluded.params,
                    epoch=auto_security.epoch+1""", passwd)
            row = db.execute("SELECT id FROM auto_keys WHERE kind='admin' AND revoked_at IS NULL").fetchone()
            key = self._write_key(db, "admin", "管理员", row["id"] if row else None) if rotate_key else {}
            self.sessions.clear()
            return key | self.credentials()

    def _write_key(self, db, kind, note, key_id):
        lookup, secret = secrets.token_hex(12), b64(secrets.token_bytes(32))
        token = f"{PREFIXES[kind]}.{lookup}.{secret}"
        now = self.clock()
        digest = self._mac("credential-v1", kind, lookup, secret)
        if key_id is None:
            key_id = uid()
            db.execute("""INSERT INTO auto_keys(id,name,kind,lookup_id,digest,last4,created_at)
                VALUES (?,?,?,?,?,?,?)""", (key_id, note, kind, lookup, digest, secret[-4:], now))
        else:
            db.execute("""UPDATE auto_keys SET lookup_id=?,digest=?,last4=?,created_at=?,epoch=epoch+1
                WHERE id=?""", (lookup, digest, secret[-4:], now, key_id))
        row = db.execute("SELECT * FROM auto_keys WHERE id=?", (key_id,)).fetchone()
        return self._view(row) | {"token": token}

    def list_keys(self):
        return [self._view(row) for row in self.repo.rows(
            "SELECT * FROM auto_keys WHERE kind='bot' ORDER BY created_at DESC,id")]

    def issue(self, note):
        if (not isinstance(note, str) or not 1 <= len(note.strip()) <= 80
                or any(not ch.isprintable() for ch in note)):
            raise ValueError("请输入 1 至 80 个字符的钥匙备注。")
        self._secret("key_digest")
        with self.repo.write() as db:
            return self._write_key(db, "bot", note.strip(), None)

    def change_key(self, key_id, rotate):
        if rotate:
            self._secret("key_digest")
        with self.repo.write() as db:
            row = db.execute("SELECT * FROM auto_keys WHERE id=? AND kind='bot'", (key_id,)).fetchone()
            if not row:
                raise KeyError(key_id)
            if rotate:
                if row["revoked_at"] is not None:
                    raise Conflict("该钥匙已吊销，请签发一把新钥匙。")
                return self._write_key(db, "bot", row["name"], key_id)
            db.execute("""UPDATE auto_keys SET revoked_at=?,digest=NULL,epoch=epoch+1
                WHERE id=? AND revoked_at IS NULL""", (self.clock(), key_id))
            return self._view(db.execute("SELECT * FROM auto_keys WHERE id=?", (key_id,)).fetchone())

    def verify(self, token):
        match = TOKEN.fullmatch(token or "")
        if not match:
            return None
        prefix, lookup, secret = match.groups()
        kind = "admin" if prefix == PREFIXES["admin"] else "bot"
        row = self.repo.one("SELECT * FROM auto_keys WHERE lookup_id=? AND kind=?", (lookup, kind))
        digest = self._mac("credential-v1", kind, lookup, secret)
        expected = row["digest"] if row and row["digest"] is not None else bytes(32)
        if hmac.compare_digest(digest, expected) and row and row["revoked_at"] is None:
            return Key(row["id"], row["epoch"], kind)
        return None

    def active(self, key):
        return self.repo.one("""SELECT 1 FROM auto_keys WHERE id=? AND kind=? AND epoch=?
            AND revoked_at IS NULL""", (key.id, key.kind, key.epoch)) is not None

    def login(self, peer, mode, password, token):
        bucket = self._mac("login-v1", "admin", peer).hex()
        with self.lock:
            now = self.clock()
            row = self.repo.one("SELECT * FROM auto_login_limits WHERE bucket=?", (bucket,))
            if row and row["locked_until"] > now:
                raise AccessError(429, "LOGIN_LOCKED", math.ceil(row["locked_until"] - now))
            passwd = self._password()
            password_ok = False
            if password and len(password) <= 256:
                try:
                    value = digest_password(password, passwd["salt"] if passwd else bytes(16))
                    password_ok = bool(passwd and hmac.compare_digest(value, passwd["digest"]))
                except UnicodeError:
                    pass
            key = self.verify(token)
            key_ok = key is not None and key.kind == "admin"
            allowed = password_ok and key_ok if mode == "public" else password_ok or key_ok
            if allowed:
                with self.repo.write() as db:
                    db.execute("DELETE FROM auto_login_limits WHERE bucket=?", (bucket,))
                self._prune_sessions(now)
                if len(self.sessions) >= 512:
                    self.sessions.pop(min(self.sessions, key=lambda sid: self.sessions[sid].seen))
                sid, csrf = b64(secrets.token_bytes(32)), b64(secrets.token_bytes(32))
                self.sessions[sid] = Session(csrf, now, now)
                return sid, csrf
            failures = (row["failures"] if row and not row["locked_until"]
                        and row["last_failure_at"] > now - LOGIN_RECORD_TTL else 0) + 1
            with self.repo.write() as db:
                db.execute("""INSERT INTO auto_login_limits(bucket,failures,locked_until,last_failure_at)
                    VALUES (?,?,?,?) ON CONFLICT(bucket) DO UPDATE SET failures=excluded.failures,
                    locked_until=excluded.locked_until,last_failure_at=excluded.last_failure_at""",
                           (bucket, failures, now + LOGIN_COOLDOWN if failures >= 5 else 0, now))
            if failures >= 5:
                raise AccessError(429, "LOGIN_LOCKED", LOGIN_COOLDOWN)
            raise AccessError(401, "UNAUTHORIZED")

    @staticmethod
    def _session_alive(session, now):
        return now - session.seen < 1800 and now - session.issued < 28800

    def _prune_sessions(self, now):
        for sid in tuple(self.sessions):
            if not self._session_alive(self.sessions[sid], now):
                del self.sessions[sid]

    def session(self, sid):
        with self.lock:
            now = self.clock()
            self._prune_sessions(now)
            session = self.sessions.get(sid)
            if session:
                session.seen = now
                return session.csrf
        return None

    def logout(self, sid):
        with self.lock:
            self.sessions.pop(sid, None)

    def key_csrf(self, key):
        epoch = self.repo.one("SELECT epoch FROM auto_security WHERE id='admin_password'")
        return b64(self._mac("admin-csrf-v1", key.id, key.epoch, epoch["epoch"] if epoch else 0))

    def signature(self, audience, key, job, asset, role, exp):
        return b64(self._mac("asset-v1", audience, key.id, key.epoch, job, asset, role, exp, file=True))
