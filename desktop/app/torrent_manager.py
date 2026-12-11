"""Own one torrent worker and recover private checkpoints independently of the media queue."""
import base64
import hashlib
import hmac
import json
import logging
import os
import queue
import re
import sqlite3
import struct
import subprocess
import time
from pathlib import Path
from threading import Event, RLock, Thread
from uuid import UUID, uuid4

from shared.engine.errors import MediaError
from shared.engine.probe import NO_WINDOW
from shared.engine.runtime_paths import SOURCE_ROOT

from .media_tools import retry_fs
from .config import TORRENT_DEFAULTS, Settings
from .platform_runtime import WindowsPrivacy, checked_media_path, entry_args, process_command, verify_private
from .platform_win.job_object import JobObject
from .repository import Conflict
from .torrent_policy import (MAX_METADATA, PUBLIC_TRACKERS, build_network_policy, diagnose_torrent_network, filter_trackers,
                             parse_magnet, parse_torrent_bytes, refresh_public_trackers)
from .torrent_publish import TorrentPublisher, check_space, checked_path, volume
from .torrent_runtime import VERSION
from .torrent_schema import DISPATCH_FILTER
from .torrent_worker import MAX_REPLY, MAX_REQUEST, PROTOCOL_VERSION

LOG = logging.getLogger(__name__)
QUOTAS = {"metadata": 2, "download": 2, "publish": 1, "seed": 4}
COUNT_FIELDS = ("metadata", "downloading", "publishing", "seeding")
DISPATCH_FALLBACK_SECONDS = 30
METADATA_TIMEOUT_SECONDS = 180
DISPATCH_TASKS_SQL = f"""SELECT id, source_kind, title, destination, content_state, share_state, user_intent,
    policy_json, error_code, generation, resume_gen, sequential, downloaded_bytes, uploaded_bytes,
    seeding_seconds FROM torrent_tasks INDEXED BY torrent_dispatch_pending
    WHERE {DISPATCH_FILTER} ORDER BY created_at,id"""
RESUME_HEADER = struct.Struct(">8sQ32s")
RESUME_MAGIC = b"SYRESUM1"
RESUME_LIMIT = 64 * 1024**2
RESUME_NAME = re.compile(r"resume\.([1-9][0-9]{0,18})\.bin")
REPLY_TYPES = {"ping": "pong", "configure": "configured"}


class TorrentWorkerError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class TorrentManager:
    QUOTAS = QUOTAS

    def __init__(self, root, repo, *, settings=None, proxy_fn=None, destination_guard=None,
                 clock=time.time, seed_clock=time.monotonic, autostart=True):
        self.root, self.repo = Path(root).absolute(), repo
        self.settings = settings if settings is not None else Settings(self.root / "settings.json")
        self.proxy_fn = proxy_fn or (lambda: {"mode": "direct"})
        self.clock, self.seed_clock = clock, seed_clock
        self.publisher = TorrentPublisher(self.root, repo, destination_guard, clock)
        self._autostart = autostart and settings is not None
        self.state_lock = RLock()
        self.lifecycle_lock = RLock()
        self._resume_lock = RLock()
        self._proc = self._job = self._reader = self._messages = self._ready = None
        self._closed = Event()
        self._privacy = None
        self._recovery = None
        self.recovered = {}
        self._events = queue.SimpleQueue()
        self._wake, self._stopping = Event(), Event()
        self._dispatch_requested = Event()
        self._publish_finished = Event()
        self._dispatcher = self._publishing = None
        self._publish_id = None
        self._network = None
        self._active, self._live = {}, {}
        self.view_revision = 0
        self._worker_retry = 0

    def ensure_worker(self, timeout=15):
        with self.lifecycle_lock:
            if self._closed.is_set():
                raise Conflict("磁力调度器正在关闭")
            if self._proc is not None and self._proc.poll() is None:
                return self._ready.copy()
            self._dispose_worker()
            env = os.environ.copy()
            env.pop("PYTHONPATH", None)
            env["SHIYING_DATA_DIR"] = str(self.root)
            args = entry_args("--torrent-worker", "--data-dir", str(self.root))
            self._messages = queue.Queue()
            self._events = queue.SimpleQueue()
            try:
                self._job = JobObject() if os.name == "nt" else None
                self._proc = subprocess.Popen(
                    process_command(args, env), cwd=SOURCE_ROOT, env=env, creationflags=NO_WINDOW,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                )
                if self._job is not None:
                    self._job.add(self._proc)
                reader = Thread(target=self._read_messages,
                                args=(self._proc.stdout, self._messages, self._events, self._wake),
                                name="torrent-worker-pipe", daemon=True)
                reader.start()
                self._reader = reader
                ready = self._receive(None, "ready", timeout)
                if (ready.get("version") not in (VERSION, VERSION + ".0")
                        or type(ready.get("pid")) is not int or ready["pid"] != self._proc.pid):
                    raise RuntimeError("Torrent worker handshake failed")
                self._ready = ready
                return ready.copy()
            except BaseException:
                self._dispose_worker()
                raise

    @staticmethod
    def _read_messages(stream, messages, events, wake):
        try:
            while line := stream.readline(MAX_REPLY + 1):
                if len(line) > MAX_REPLY:
                    break
                message = json.loads(line)
                if (isinstance(message, dict) and message.get("reqId") is None
                        and message.get("v") == PROTOCOL_VERSION
                        and message.get("type") in ("metadata", "tick", "fault")):
                    events.put((message["type"], message["payload"], time.monotonic()))
                    wake.set()
                else:
                    messages.put(message)
        except (OSError, ValueError, RecursionError):
            pass
        finally:
            messages.put(None)
            events.put(("worker_closed", None, time.monotonic()))
            wake.set()

    def _receive(self, req_id, expected, timeout):
        try:
            message = self._messages.get(timeout=max(0, timeout))
        except queue.Empty:
            raise TimeoutError(f"Torrent worker timed out waiting for {expected}") from None
        if (not isinstance(message, dict) or type(message.get("v")) is not int
                or message["v"] != PROTOCOL_VERSION or "reqId" not in message or message["reqId"] != req_id
                or not isinstance(message.get("payload"), dict)):
            raise RuntimeError("Torrent worker returned an invalid reply or closed the pipe")
        payload = message["payload"]
        if message.get("type") == "error" and req_id is not None:
            raise TorrentWorkerError(payload["code"], payload["message"])
        if message.get("type") != expected:
            raise RuntimeError(f"Expected {expected} from torrent worker")
        return payload

    @staticmethod
    def _request(cmd, payload):
        if not isinstance(cmd, str) or not isinstance(payload, dict):
            raise ValueError("Torrent worker command or payload is invalid")
        req_id = uuid4().hex
        data = (json.dumps({"v": PROTOCOL_VERSION, "type": cmd, "reqId": req_id, "payload": payload},
                           separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
        if len(data) > MAX_REQUEST:
            raise ValueError("Torrent worker request is too large")
        return req_id, data

    def _exchange(self, request, expected, timeout):
        req_id, data = request
        self._proc.stdin.write(data)
        self._proc.stdin.flush()
        return self._receive(req_id, expected, timeout)

    def call(self, cmd, payload, timeout=15):
        request = self._request(cmd, payload)
        with self.lifecycle_lock:
            deadline = time.monotonic() + timeout
            self.ensure_worker(timeout=timeout)
            try:
                result = self._exchange(request, REPLY_TYPES.get(cmd, cmd), deadline - time.monotonic())
                if cmd == "shutdown":
                    self._proc.wait(timeout=max(0, deadline - time.monotonic()))
                    self._dispose_worker()
                return result
            except TorrentWorkerError:
                raise
            except BaseException:
                self._dispose_worker()
                raise

    def stop_worker(self, timeout=8):
        with self.lifecycle_lock:
            if self._proc is None:
                return True
            deadline = time.monotonic() + timeout
            try:
                if self._proc.poll() is None:
                    self._exchange(self._request("shutdown", {}), "shutdown", timeout)
                    self._proc.wait(timeout=max(0, deadline - time.monotonic()))
                return self._proc.returncode == 0
            except (RuntimeError, OSError, subprocess.TimeoutExpired):
                return False
            finally:
                self._dispose_worker()

    def _dispose_worker(self):
        proc = self._proc
        if self._job is not None:
            self._job.close()
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=3)
            if self._reader is not None:
                self._reader.join(timeout=2)
            proc.stdin.close()
            proc.stdout.close()
        self._proc = self._job = self._reader = self._messages = self._ready = None
        self._set_network(None)

    def _set_network(self, config):
        if self._network != config:
            self._network = config
            self.view_revision += 1

    def _clear_live(self):
        if self._live:
            self._live.clear()
            self.view_revision += 1

    def active_counts(self):
        row = self.repo.one("""SELECT
            COUNT(CASE WHEN content_state='metadata' THEN 1 END) AS metadata,
            COUNT(CASE WHEN content_state='downloading' THEN 1 END) AS downloading,
            COUNT(CASE WHEN content_state='publishing' THEN 1 END) AS publishing,
            COUNT(CASE WHEN share_state='seeding' AND user_intent='run' THEN 1 END) AS seeding
            FROM torrent_tasks
            WHERE content_state IN ('metadata','downloading','publishing') OR share_state='seeding'""")
        return {key: row[key] for key in COUNT_FIELDS}

    def active_total(self):
        return self.repo.one("""SELECT count(*) AS n FROM torrent_tasks
            WHERE content_state='publishing' OR (user_intent='run' AND
               (content_state IN ('metadata','queued','downloading') OR share_state='seeding'))""")["n"]

    def busy(self):
        return bool(self.active_total())

    @staticmethod
    def _resume_identity(task_id, generation):
        if type(generation) is not int or not 1 <= generation < 2**63:
            raise ValueError("Invalid torrent checkpoint generation")
        return UUID(str(task_id)), generation.to_bytes(8, "big")

    def _checkpoint_dir(self, task, *, create=False):
        checked_media_path(self.root)
        for names in (("torrents",), ("torrents", str(task))):
            folder = self.root.joinpath(*names)
            if create and not os.path.lexists(folder):
                if os.name == "nt":
                    self._windows_privacy().create(folder, directory=True)
                else:
                    folder.mkdir(exist_ok=True, mode=0o700)
            checked_media_path(self.root, *names)
            self._verify_private(folder, directory=True)
        return folder

    def _windows_privacy(self):
        if self._privacy is None:
            self._privacy = WindowsPrivacy()
        return self._privacy

    def _verify_private(self, path, *, directory=False):
        if os.name == "nt":
            self._windows_privacy().verify(path, directory)
        else:
            verify_private(path, directory)

    def _write_checkpoint(self, target, header, data):
        temporary = target.with_name(".resume-" + uuid4().hex)
        fd = (self._windows_privacy().create(temporary) if os.name == "nt" else
              os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        try:
            with os.fdopen(fd, "wb") as pending:
                pending.write(header)
                pending.write(data)
                pending.flush()
                os.fsync(pending.fileno())
            retry_fs(lambda: os.replace(temporary, target))
        finally:
            temporary.unlink(missing_ok=True)

    def save_resume(self, task_id, generation, data):
        task, generation_bytes = self._resume_identity(task_id, generation)
        if type(data) is not bytes or not 0 < len(data) <= RESUME_LIMIT:
            raise ValueError("Invalid torrent checkpoint data")
        header = RESUME_HEADER.pack(RESUME_MAGIC, generation, hashlib.sha256(
            task.bytes + generation_bytes + data).digest())
        with self._resume_lock:
            if self._closed.is_set():
                raise Conflict("磁力调度器正在关闭")
            with self.repo.write() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT resume_gen FROM torrent_tasks WHERE id=?", (str(task),)).fetchone()
                if row is None or generation != row["resume_gen"] + 1:
                    raise Conflict("磁力任务或续传代次已变化")
                folder = self._checkpoint_dir(task, create=True)
                target = folder / f"resume.{generation}.bin"
                if os.path.lexists(target):
                    checked_media_path(folder, target.name, file=True)
                    self._verify_private(target)
                self._write_checkpoint(target, header, data)
                db.execute("UPDATE torrent_tasks SET resume_gen=? WHERE id=?", (generation, str(task)))
            self._prune_checkpoints(folder, generation)
        return target

    @staticmethod
    def _prune_checkpoints(folder, generation):
        try:
            for file in folder.iterdir():
                match = RESUME_NAME.fullmatch(file.name)
                if match and int(match[1]) < generation - 1:
                    checked = checked_media_path(folder, file.name, file=True)
                    retry_fs(checked.unlink)
        except OSError as exc:
            LOG.warning("无法清理旧磁力续传代次（%s）", type(exc).__name__)

    def read_resume(self, task_id, generation):
        task, generation_bytes = self._resume_identity(task_id, generation)
        with self._resume_lock:
            folder = self._checkpoint_dir(task)
            file = checked_media_path(folder, f"resume.{generation}.bin", file=True)
            self._verify_private(file)
            with file.open("rb") as stream:
                size = os.fstat(stream.fileno()).st_size - RESUME_HEADER.size
                if not 0 < size <= RESUME_LIMIT:
                    raise ValueError("Invalid torrent checkpoint size")
                header = stream.read(RESUME_HEADER.size)
                if len(header) != RESUME_HEADER.size:
                    raise ValueError("Incomplete torrent checkpoint header")
                magic, stored_gen, digest = RESUME_HEADER.unpack(header)
                data = stream.read(size + 1)
            actual = hashlib.sha256(task.bytes + generation_bytes + data).digest()
            if (magic != RESUME_MAGIC or stored_gen != generation or len(data) != size
                    or not hmac.compare_digest(digest, actual)):
                raise ValueError("Torrent checkpoint generation or SHA-256 mismatch")
            return data

    def recover(self):
        """Run checkpoint and publication recovery before dispatch."""
        with self.lifecycle_lock:
            if self._closed.is_set():
                return None
            if self._recovery is None or not self._recovery.is_alive():
                self._recovery = Thread(target=self._recover_checkpoints, name="torrent-recovery", daemon=True)
                self._recovery.start()
            return self._recovery

    def _recover_checkpoints(self):
        found = {}
        rows = self.repo.rows("""SELECT id, resume_gen FROM torrent_tasks
            WHERE content_state NOT IN ('failed','cancelled') AND user_intent!='cancel'
              AND (content_state!='published' OR share_state='seeding')""")
        for row in rows:
            if self._closed.is_set():
                return
            task, generation = row["id"], row["resume_gen"]
            found[task] = None
            if type(generation) is not int:
                continue
            for candidate in (generation, generation - 1):
                if candidate <= 0:
                    continue
                try:
                    self.read_resume(task, candidate)
                except (OSError, ValueError):
                    continue
                found[task] = candidate
                break
        self.recovered = found
        if self._autostart:
            self.start()

    def start(self):
        with self.state_lock:
            if self._stopping.is_set() or self._closed.is_set():
                return
            if self._dispatcher is None:
                self._dispatcher = Thread(target=self._loop, name="torrent-dispatch", daemon=True)
                self._dispatcher.start()
            self._request_dispatch()

    def _request_dispatch(self):
        self._dispatch_requested.set()
        self._wake.set()

    def _settings(self):
        with self.settings.lock:
            return {key: self.settings.get(key) for key in TORRENT_DEFAULTS}

    def _encode_source(self, data):
        encoded = self.repo.seal(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
        return encoded.encode("utf-8") if isinstance(encoded, str) else encoded

    def _source(self, row):
        return json.loads(self.repo.unseal(row["source_ref"]))

    def _task(self, task_id):
        row = self.repo.one("SELECT * FROM torrent_tasks WHERE id=?", (task_id,))
        if row is None:
            raise Conflict("磁力任务不存在")
        return row

    @staticmethod
    def _policy(row):
        return json.loads(row["policy_json"])

    @staticmethod
    def _rpc(row):
        return {"taskId": row["id"], "generation": row["generation"]}

    def _update(self, task_id, **fields):
        fields["updated_at"] = self.clock()
        with self.repo.write() as db:
            db.execute("UPDATE torrent_tasks SET " + ",".join(f"{key}=?" for key in fields) + " WHERE id=?",
                       (*fields.values(), task_id))

    @staticmethod
    def _error(exc):
        if isinstance(exc, MediaError):
            return exc.code, exc.details.get("raw") or str(exc)
        if isinstance(exc, TorrentWorkerError):
            return exc.code, str(exc)
        if isinstance(exc, ValueError):
            return "INVALID_TORRENT", "磁力链接或种子数据未通过校验"
        return "TORRENT_IO", "磁力任务无法完成，请检查种子工具、工作目录或目标磁盘"

    def _destination(self, destination):
        return self.publisher.destination(self.settings.default_file_directory() if destination is None else destination)

    def _insert(self, kind, source, parsed, destination, *, bot_key=None, reuse_active=False):
        origin = "automation" if bot_key else "desktop"
        initial_state = "metadata" if bot_key else "queued"
        folder = self._destination(destination)
        settings = self._settings()
        task_id, now = str(uuid4()), self.clock()
        policy = {"seedMode": settings["torrentSeedMode"], "shareRatio": settings["torrentShareRatio"],
                  "seedMinutes": settings["torrentSeedMinutes"]}
        with self.state_lock:
            if self._stopping.is_set():
                raise Conflict("磁力调度器正在关闭")
            try:
                with self.repo.write() as db:
                    db.execute("""INSERT INTO torrent_tasks
                        (id,origin,source_kind,source_ref,infohash_v1,infohash_v2,title,destination,
                        content_state,policy_json,created_at,updated_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                               (task_id, origin, kind, self._encode_source(source), parsed["infohashV1"],
                                parsed["infohashV2"], parsed["title"], str(folder), initial_state,
                                json.dumps(policy), now, now))
                    if bot_key:
                        db.execute("INSERT INTO torrent_bot_owners(task_id,key_id) VALUES (?,?)", (task_id, bot_key))
            except sqlite3.IntegrityError:
                if reuse_active:
                    existing = self.repo.one("""SELECT * FROM torrent_tasks
                        WHERE (infohash_v1=? OR infohash_v2=?) AND content_state NOT IN ('failed','cancelled')
                        ORDER BY created_at LIMIT 1""", (parsed["infohashV1"], parsed["infohashV2"]))
                    if existing:
                        return self._view(existing) | {"duplicate": True}
                raise Conflict("已有相同磁力或种子任务") from None
            self.start()
            return self._view(self._task(task_id))

    def add_magnet(self, uri, destination=None, reuse_active=False):
        return self.add_parsed_magnet(parse_magnet(uri), destination, reuse_active=reuse_active)

    def add_parsed_magnet(self, magnet, destination=None, **options):
        source = {"uri": magnet["uri"], "trackers": magnet["trackers"]}
        return self._insert("magnet", source, magnet, destination, **options)

    def add_file(self, path, destination=None, reuse_active=False):
        file = Path(path).absolute()
        if file.suffix.casefold() != ".torrent":
            raise ValueError("请选择本地 .torrent 文件")
        checked_path(file, file=True)
        with file.open("rb") as stream:
            parsed = parse_torrent_bytes(stream.read(MAX_METADATA + 1))
        source = {"torrent": base64.b64encode(parsed["torrentBytes"]).decode("ascii"), "trackers": parsed["trackers"]}
        return self._insert("file", source, parsed, destination, reuse_active=reuse_active)

    def list_files(self, task_id, query="", ext="", offset=0, limit=200):
        row = self._task(task_id)
        if (not isinstance(query, str) or not isinstance(ext, str) or len(query) > 512 or len(ext) > 32
                or type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= 200):
            raise ValueError("清单筛选或分页参数无效")
        policy = self._policy(row)
        pads = set(policy.get("pad", []))
        files = self.repo.rows("SELECT * FROM torrent_files WHERE task_id=? ORDER BY file_index", (task_id,))
        suffix = ext.casefold().lstrip(".")
        query = query.casefold()
        matches = [f for f in files if f["file_index"] not in pads and query in f["rel_path"].casefold()
                   and (not suffix or Path(f["rel_path"]).suffix.casefold().lstrip(".") == suffix)]
        return {"taskId": task_id, "total": len(matches), "offset": offset, "limit": limit,
                "files": [{"index": f["file_index"], "path": f["rel_path"], "size": f["size_bytes"],
                           "selected": bool(f["selected"])} for f in matches[offset:offset + limit]]}

    def _private(self, task_id, *, create=False):
        task = UUID(task_id)
        parent = self._checkpoint_dir(task, create=create)
        payload = parent / "payload"
        if create and not os.path.lexists(payload):
            if os.name == "nt":
                self._windows_privacy().create(payload, directory=True)
            else:
                payload.mkdir(mode=0o700)
        checked_media_path(parent, "payload")
        self._verify_private(payload, directory=True)
        return payload

    def _selected(self, task_id):
        return self.repo.rows("SELECT * FROM torrent_files WHERE task_id=? AND selected=1 ORDER BY file_index", (task_id,))

    def _reservations(self, exclude):
        reserved = {}
        for row in self.repo.rows("""SELECT destination, selected_bytes, downloaded_bytes, policy_json
                FROM torrent_tasks WHERE id!=? AND selected_bytes>0
                AND content_state IN ('queued','downloading','publishing') AND user_intent!='cancel'""", (exclude,)):
            policy = self._policy(row)
            target = self.publisher.destination(row["destination"])
            target_id = volume(target)[1]
            reserved[target_id] = reserved.get(target_id, 0) + row["selected_bytes"]
            if not policy.get("verified"):
                left = max(0, policy.get("workBytes", row["selected_bytes"]) - row["downloaded_bytes"])
                current_id = volume(self.root)[1]
                reserved[current_id] = reserved.get(current_id, 0) + left
        return reserved

    def confirm(self, task_id, selected_indices, destination=None, sequential=False):
        if (not isinstance(selected_indices, (list, tuple)) or not selected_indices
                or len(selected_indices) > 10_000 or any(type(index) is not int for index in selected_indices)
                or len(set(selected_indices)) != len(selected_indices) or type(sequential) is not bool):
            raise ValueError("请选择有效且不重复的种子文件索引")
        with self.state_lock:
            row = self._task(task_id)
            if row["content_state"] != "awaiting_selection":
                raise Conflict("仅可确认已取得清单的磁力任务")
            policy, indices = self._policy(row), set(selected_indices)
            files = self.repo.rows("SELECT * FROM torrent_files WHERE task_id=?", (task_id,))
            if not indices <= {f["file_index"] for f in files} - set(policy["pad"]):
                raise ValueError("选择包含不存在的文件或对齐填充文件")
            selected = sum(f["size_bytes"] for f in files if f["file_index"] in indices)
            if not selected:
                raise ValueError("请选择至少一个非空文件")
            directory = self._destination(row["destination"] if destination is None else destination)
            private = self._private(task_id, create=True)
            required = min(row["total_bytes"], selected + 2 * policy["pieceLength"] * len(indices))
            check_space(private, directory, required, selected, reserved=self._reservations(task_id))
            policy["workBytes"] = required
            with self.repo.write() as db:
                db.executemany("UPDATE torrent_files SET selected=1 WHERE task_id=? AND file_index=?",
                               ((task_id, index) for index in indices))
                db.execute("""UPDATE torrent_tasks SET content_state='queued',user_intent='run',selected_bytes=?,
                              sequential=?,destination=?,policy_json=?,error_code=NULL,error_message=NULL,
                              updated_at=? WHERE id=?""",
                           (selected, int(sequential), str(directory), json.dumps(policy), self.clock(), task_id))
            self.start()
            return self._view(self._task(task_id))

    def action(self, task_id, action):
        with self.state_lock:
            row = self._task(task_id)
            state, share = row["content_state"], row["share_state"]
            if action == "stop_seed":
                if not (self._policy(row).get("verified") or share == "seeding"):
                    raise Conflict("磁力任务尚未进入做种阶段")
                self._halt_seed(row, "stopped_manual", manual=True)
            elif action == "pause":
                if row["user_intent"] in ("stop_seed", "cancel") or state in ("failed", "cancelled", "awaiting_selection"):
                    raise Conflict("当前磁力任务不能暂停")
                updates = {"user_intent": "pause"}
                if state in ("downloading", "metadata"):
                    updates["content_state"] = "queued"
                self._update(task_id, **updates)
                self._drop(row, checkpoint=True)
            elif action == "resume":
                if row["user_intent"] != "pause":
                    raise Conflict("仅可恢复已暂停的磁力任务")
                self._update(task_id, user_intent="run", error_code=None, error_message=None)
            elif action == "retry_metadata":
                if state not in ("metadata", "queued", "failed") or self._policy(row).get("manifest"):
                    raise Conflict("当前任务无法重新获取文件清单")
                try:
                    self._update(task_id, content_state="metadata", user_intent="run",
                                 error_code=None, error_message=None)
                except sqlite3.IntegrityError:
                    raise Conflict("已有相同磁力或种子任务") from None
                self._drop(row)
            elif action == "retry_publish":
                if state != "failed" or not self._policy(row).get("verified") or row["user_intent"] == "cancel":
                    raise Conflict("没有可重试发布的磁力任务")
                self._update(task_id, content_state="queued", error_code=None, error_message=None)
            elif action in ("cancel", "delete"):
                if self._publishing is not None and self._publishing.is_alive() and task_id == self._publish_id:
                    raise Conflict("集合正在提交，请等待发布完成")
                pending = self.repo.one("SELECT * FROM torrent_publish_intents WHERE task_id=?", (task_id,))
                if pending:
                    self.publisher.recover_intent(pending)
                if action == "delete":
                    with self.repo.write() as db:
                        db.execute("DELETE FROM torrent_tasks WHERE id=?", (task_id,))
                else:
                    self._update(task_id, content_state="cancelled", user_intent="cancel",
                                 share_state="stopped_manual" if share == "seeding" else share)
                self._drop(row)
                if action == "delete":
                    self._request_dispatch()
                    return {"id": task_id, "deleted": True}
            else:
                raise ValueError("不支持的磁力任务操作")
            self.start()
            return self._view(self._task(task_id))

    def list_collections(self, *, check=True):
        records = self.repo.rows("SELECT * FROM torrent_collections ORDER BY created_at DESC,id")
        if check:
            records = [self.publisher.check_collection_status(row["id"]) for row in records]
        return [{"id": row["id"], "taskId": row["task_id"], "title": row["title"],
                 "rootPath": row["root_path"], "fileCount": row["file_count"], "totalBytes": row["total_bytes"],
                 "status": row["status"], "createdAt": row["created_at"]} for row in records if row is not None]

    def check_collection_status(self, collection_id):
        return self.publisher.check_collection_status(collection_id)

    def collection_files(self, collection_id):
        if not self.check_collection_status(collection_id):
            raise Conflict("磁力集合不存在")
        return [{"id": item["id"], "index": item["file_index"], "path": item["rel_path"],
                 "absolutePath": item["abs_path"], "size": item["size_bytes"], "sha256": item["sha256"],
                 "mime": item["mime"], "status": item["status"]} for item in self.repo.rows(
                     "SELECT * FROM torrent_asset_files WHERE collection_id=? ORDER BY file_index", (collection_id,))]

    def refresh_trackers(self, persist=True):
        if type(persist) is not bool:
            raise ValueError("更新加速节点的设置无效")
        result = refresh_public_trackers(self.proxy_fn)
        updated = self.clock()
        if persist:
            self.settings.update(torrentTrackers=result, torrentTrackersUpdatedAt=updated)
        return {"count": len(result), "updatedAt": updated, "trackers": result}

    def diagnose_network(self):
        return diagnose_torrent_network(self.proxy_fn, self._settings())

    def _view(self, row, selected_count=0):
        policy = self._policy(row)
        live = self._live.get(row["id"], {})
        network = self._network
        remaining = None
        if policy.get("seedMode") == "moderate" and row["share_state"] in ("none", "seeding"):
            remaining = max(0, int(policy["seedMinutes"] * 60 - row["seeding_seconds"] + 0.999))
        selected = row["selected_bytes"]
        wanted = row.get("wanted_done")
        if wanted is None:
            wanted = live.get("wantedDone", row["downloaded_bytes"] or 0)
        wanted = selected if policy.get("verified") else min(wanted, selected)
        return {"id": row["id"], "title": row["title"], "sourceKind": row["source_kind"],
                "origin": row["origin"], "createdAt": row["created_at"], "selectedCount": selected_count,
                "seedMode": policy.get("seedMode"), "canRetryMetadata": not policy.get("manifest"),
                "canRetryPublish": (row["content_state"] == "failed" and bool(policy.get("verified"))
                                    and row["user_intent"] != "cancel"),
                "contentState": row["content_state"], "shareState": row["share_state"],
                "userIntent": row["user_intent"], "destination": row["destination"],
                "infohashV1": row["infohash_v1"], "infohashV2": row["infohash_v2"],
                "isPrivate": policy.get("private"), "isMultiFile": policy.get("multi"),
                "selectedBytes": row["selected_bytes"], "totalBytes": row["total_bytes"],
                "downloadedBytes": row["downloaded_bytes"], "uploadedBytes": row["uploaded_bytes"],
                "seedingSeconds": row["seeding_seconds"], "seedRemainingSeconds": remaining,
                "errorCode": row["error_code"], "errorMessage": row["error_message"],
                "updatedAt": row["updated_at"],
                "usingProxy": bool(network["proxy"]) if network is not None else None,
                "wantedDone": wanted,
                "wantedTotal": live.get("wantedTotal") or selected,
                **{key: live.get(key, 0) for key in ("downloadRate", "uploadRate", "numPeers", "numSeeds",
                                                    "listPeers", "handshakedPeers", "workingTrackers", "dhtNodes")}}

    def jobs(self):
        rows = self.repo.rows("""SELECT t.id,t.title,t.source_kind,t.origin,t.created_at,t.policy_json,
            t.content_state,t.share_state,t.user_intent,t.destination,t.infohash_v1,t.infohash_v2,
            t.selected_bytes,t.total_bytes,t.downloaded_bytes,t.wanted_done,t.uploaded_bytes,t.seeding_seconds,
            t.error_code,t.error_message,t.updated_at,COALESCE(f.n,0) AS selected_count FROM torrent_tasks t
            LEFT JOIN (SELECT task_id, count(*) AS n FROM torrent_files WHERE selected=1 GROUP BY task_id) f
            ON f.task_id=t.id ORDER BY t.created_at,t.id""")
        return [self._view(row, row["selected_count"]) for row in rows]

    def network_changed(self):
        with self.state_lock:
            if self._active:
                self._reset_worker(checkpoint=True)
            self._request_dispatch()

    def _reset_worker(self, *, checkpoint=False):
        if checkpoint and self._proc is not None and self._proc.poll() is None:
            self._pause_all()
            for task_id, active in tuple(self._active.items()):
                if active["phase"] != "metadata":
                    row = self.repo.one("SELECT id,generation FROM torrent_tasks WHERE id=?", (task_id,))
                    if row:
                        self._checkpoint(row)
        self._active.clear()
        self._clear_live()
        self.stop_worker()

    def _pause_all(self):
        for task_id, active in tuple(self._active.items()):
            try:
                self.call("pause", {"taskId": task_id, "generation": active["generation"]})
            except (TorrentWorkerError, OSError, RuntimeError):
                continue

    def _checkpoint(self, row):
        try:
            payload = self.call("save_resume", self._rpc(row))
            current = self.repo.one("SELECT resume_gen FROM torrent_tasks WHERE id=?", (row["id"],))
            if current is None:
                return None
            path = self.save_resume(row["id"], current["resume_gen"] + 1,
                                    base64.b64decode(payload["resume"], validate=True))
            self.recovered[row["id"]] = current["resume_gen"] + 1
            return path
        except (OSError, ValueError, Conflict, RuntimeError) as exc:
            LOG.warning("磁力续传保存失败（%s）", getattr(exc, "code", type(exc).__name__))
            return None

    def _resume_data(self, row):
        for generation in (row["resume_gen"], row["resume_gen"] - 1):
            if generation > 0:
                try:
                    return base64.b64encode(self.read_resume(row["id"], generation)).decode("ascii")
                except (OSError, ValueError):
                    continue
        return None

    def _drop(self, row, *, checkpoint=False, command="remove"):
        task_id = row["id"]
        active = self._active.pop(task_id, None)
        if self._live.pop(task_id, None) is not None:
            self.view_revision += 1
        if active is None or self._proc is None or self._proc.poll() is not None:
            return
        try:
            if checkpoint and active["phase"] != "metadata":
                self.call("pause", self._rpc(row))
                self._checkpoint(row)
            if self._proc is not None:
                self.call(command, self._rpc(row))
        except (OSError, RuntimeError) as exc:
            if getattr(exc, "code", None) != "NO_HANDLE":
                self._reset_worker()

    def _halt_seed(self, row, share, *, manual=False):
        if manual:
            self._update(row["id"], user_intent="stop_seed", share_state=share)
        self._drop(row, command="stop_seed")
        if not manual:
            self._update(row["id"], share_state=share)

    def _accept_metadata(self, row, metadata, *, source=None):
        task_id = row["id"]
        policy = self._policy(row)
        if not metadata["files"]:
            raise ValueError("No torrent files")
        policy |= {"manifest": True, "private": metadata["isPrivate"], "multi": metadata["isMultiFile"],
                   "pad": [f["index"] for f in metadata["files"] if f["pad"]],
                   "pieceLength": metadata["pieceLength"]}
        if source is None:
            source = self._source(row)
        if "torrent" in metadata:
            source["torrent"] = metadata["torrent"]
            source.pop("uri", None)
        total = sum(f["size"] for f in metadata["files"])
        with self.repo.write() as db:
            db.execute("""UPDATE torrent_tasks SET infohash_v1=?,infohash_v2=?,title=?,total_bytes=?,
                          source_ref=?,policy_json=?,content_state='awaiting_selection',
                          error_code=NULL,error_message=NULL,updated_at=? WHERE id=?""",
                       (metadata["infohashV1"], metadata["infohashV2"], metadata["title"], total,
                        self._encode_source(source), json.dumps(policy), self.clock(), task_id))
            db.executemany("INSERT INTO torrent_files VALUES (?,?,?,?,?,0)",
                           ((task_id, f["index"], f["path"], f["normKey"], f["size"]) for f in metadata["files"]))
        self._drop(row)

    def _attach(self, row, phase):
        task_id = row["id"]
        try:
            self._private(task_id, create=True)
            source = self._source(self.repo.one("SELECT source_ref FROM torrent_tasks WHERE id=?", (task_id,)))
        except (OSError, ValueError, MediaError) as exc:
            code, message = self._error(exc)
            if phase == "seed":
                self._update(task_id, user_intent="pause", error_code=code, error_message=message)
            else:
                self._update(task_id, content_state="failed", error_code=code, error_message=message)
            return
        row["generation"] += 1
        updates = {"generation": row["generation"], "error_code": None, "error_message": None}
        if phase in ("metadata", "download"):
            updates["content_state"] = "metadata" if phase == "metadata" else "downloading"
        if phase == "seed":
            updates["share_state"] = "seeding"
        self._update(task_id, **updates)
        settings = self._settings()
        fallback = filter_trackers(settings["torrentTrackers"] or PUBLIC_TRACKERS)
        payload = self._rpc(row) | source | {"extraTrackers": fallback}
        # The worker can use these for unknown magnets and strips them when
        # the metadata identifies a private torrent.
        if phase != "metadata":
            files = self.repo.rows("SELECT selected FROM torrent_files WHERE task_id=? ORDER BY file_index", (task_id,))
            payload |= {"priorities": [4 if item["selected"] else 0 for item in files],
                        "sequential": bool(row["sequential"]), "resume": self._resume_data(row),
                        "seedOnly": phase == "seed"}
        self._active[task_id] = {"generation": row["generation"], "phase": phase,
                                 "started": time.monotonic(), "checkpoint": time.monotonic(),
                                 "baseDownload": row["downloaded_bytes"], "baseUpload": row["uploaded_bytes"]}
        try:
            if phase == "metadata":
                metadata = self.call("add_metadata", payload)
                if metadata:
                    self._accept_metadata(row, metadata, source=source)
            else:
                try:
                    self.call("restore_handle", payload)
                except TorrentWorkerError:
                    if not payload["resume"] or self._proc is None:
                        raise
                    # An invalid native resume record can never change the path
                    # or the selection. Fall back to rechecking the private data.
                    payload["resume"] = None
                    self.call("restore_handle", payload)
                if phase == "download":
                    self._checkpoint(row)
        except (OSError, RuntimeError, ValueError, Conflict, MediaError, sqlite3.IntegrityError) as exc:
            self._drop(row)
            code, message = self._error(exc)
            if isinstance(exc, sqlite3.IntegrityError):
                code, message = "DUPLICATE", "元数据对应的磁力任务已存在"
            if self._proc is None and not isinstance(exc, TorrentWorkerError):
                self._worker_retry = time.monotonic() + 3
                self._update(task_id, error_code=code, error_message=message)
            elif phase == "seed":
                self._update(task_id, user_intent="pause", error_code=code, error_message=message)
            else:
                self._update(task_id, content_state="failed", error_code=code, error_message=message)

    def _seed_limit(self, policy, uploaded, downloaded, seconds):
        if policy.get("seedMode") != "moderate":
            return None
        if downloaded > 0 and uploaded / downloaded >= policy["shareRatio"]:
            return "stopped_ratio"
        if seconds >= policy["seedMinutes"] * 60:
            return "stopped_time"
        return None

    def _complete(self, row, active, uploaded, downloaded):
        task_id = row["id"]
        policy = self._policy(row) | {"verified": True}
        limit = self._seed_limit(policy, uploaded, downloaded, row["seeding_seconds"])
        seed = (policy["seedMode"] != "stop" and not limit and
                sum(a["phase"] == "seed" for a in self._active.values()) < QUOTAS["seed"])
        self._update(task_id, content_state="queued", policy_json=json.dumps(policy),
                     share_state="seeding" if seed else limit or "none")
        if seed:
            active["phase"] = "seed"
            self._checkpoint(row)
        else:
            self._drop(row, checkpoint=True, command="stop_seed")

    def _update_tick(self, event, received):
        task_id = event["taskId"]
        active = self._active.get(task_id)
        if active is None or active["generation"] != event["generation"]:
            return False
        row = self.repo.one("""SELECT id,generation,error_code,downloaded_bytes,wanted_done,uploaded_bytes,
            seeding_seconds,user_intent,selected_bytes,policy_json FROM torrent_tasks WHERE id=?""", (task_id,))
        if row is None:
            return False
        if self._live.get(task_id) != event:
            self._live[task_id] = event
            self.view_revision += 1
        if event["proxyError"]:
            active.pop("seedAt", None)
            if row["error_code"] != "PROXY":
                self._update(task_id, error_code="PROXY", error_message="磁力代理不可用，传输已暂停，禁止回退直连")
            return False
        changes = {}
        if row["error_code"] == "PROXY":
            changes |= {"error_code": None, "error_message": None}
        downloaded = max(row["downloaded_bytes"], event["totalDownload"],
                         active["baseDownload"] + event["sessionDownload"])
        uploaded = max(row["uploaded_bytes"], event["totalUpload"],
                       active["baseUpload"] + event["sessionUpload"])
        if downloaded != row["downloaded_bytes"]:
            changes["downloaded_bytes"] = downloaded
        if row["selected_bytes"] and event["wantedTotal"]:
            wanted = min(event["wantedDone"], row["selected_bytes"])
            # Resume checks can report zero before the verified pieces load.
            if row["wanted_done"] is not None:
                wanted = max(wanted, row["wanted_done"])
            if wanted != row["wanted_done"]:
                changes["wanted_done"] = wanted
        if uploaded != row["uploaded_bytes"]:
            changes["uploaded_bytes"] = uploaded
        seconds = row["seeding_seconds"]
        if active["phase"] == "seed" and event["activeSeed"] and row["user_intent"] == "run":
            now = self.seed_clock()
            last = active.get("seedAt")
            if last and 0 < received - last[1] <= 2.5:
                seconds += max(0, now - last[0])
                if seconds != row["seeding_seconds"]:
                    changes["seeding_seconds"] = seconds
            active["seedAt"] = (now, received)
        else:
            active.pop("seedAt", None)
        if changes:
            self._update(task_id, **changes)
        dispatch = False
        if active["phase"] == "download" and event["selectedFinished"] and row["user_intent"] == "run":
            self._complete(row, active, uploaded, downloaded)
            dispatch = True
        elif active["phase"] == "seed":
            limit = self._seed_limit(self._policy(row), uploaded, downloaded, seconds)
            if limit:
                self._halt_seed(row, limit)
                dispatch = True
        if task_id in self._active and active["phase"] != "metadata" and received - active["checkpoint"] >= 45:
            self._checkpoint(row)
            active["checkpoint"] = time.monotonic()
        return dispatch

    def _consume_events(self):
        dispatch = False
        while not self._events.empty():
            kind, payload, received = self._events.get_nowait()
            if kind == "tick":
                for event in payload["tasks"]:
                    dispatch = self._update_tick(event, received) or dispatch
                continue
            if kind == "worker_closed":
                if self._proc is not None:
                    self._reset_worker()
                    dispatch = True
                continue
            active = self._active.get(payload["taskId"])
            if not active or active["generation"] != payload["generation"]:
                continue
            row = self._task(payload["taskId"])
            dispatch = True
            if kind == "fault":
                self._update(row["id"], content_state="failed", share_state="none",
                             error_code=payload["code"], error_message=payload["message"])
                self._drop(row)
                continue
            try:
                self._accept_metadata(row, payload)
            except (sqlite3.IntegrityError, ValueError):
                self._update(row["id"], content_state="failed", error_code="INVALID_METADATA",
                             error_message="磁力元数据冲突或未通过安全校验")
                self._drop(row)
        return dispatch

    def _run_publish(self, row, policy, reserved):
        task_id = row["id"]
        try:
            self.publisher.publish(row, self._selected(task_id), self._private(task_id),
                                   multi=policy["multi"], reserved=reserved)
        except (MediaError, OSError, ValueError, sqlite3.Error) as exc:
            code, message = self._error(exc)
            self._update(task_id, content_state="failed", error_code=code, error_message=message)
        finally:
            self._publish_finished.set()
            self._request_dispatch()

    def _dispatch_publish(self, rows):
        if self._publish_id is not None:
            return
        for row in rows:
            if row["content_state"] not in ("queued", "publishing") or row["user_intent"] == "cancel":
                continue
            policy = self._policy(row)
            if not policy.get("verified"):
                continue
            try:
                reserved = self._reservations(row["id"])
            except (MediaError, OSError) as exc:
                code, message = self._error(exc)
                self._update(row["id"], content_state="failed", error_code=code, error_message=message)
                continue
            self._publish_id = row["id"]
            self._update(row["id"], content_state="publishing")
            self._publishing = Thread(target=self._run_publish, args=(row, policy, reserved),
                                      name="torrent-publisher", daemon=True)
            self._publishing.start()
            return

    def _candidates(self, rows):
        counts = {phase: sum(a["phase"] == phase for a in self._active.values()) for phase in QUOTAS}
        for row in rows:
            task_id, state = row["id"], row["content_state"]
            if task_id in self._active or row["user_intent"] != "run":
                continue
            policy = self._policy(row)
            if state in ("queued", "downloading", "metadata") and not policy.get("verified"):
                phase = "download" if policy.get("manifest") else "metadata"
            elif (policy.get("verified") and policy.get("seedMode") != "stop" and
                  state in ("queued", "publishing", "published", "failed") and row["share_state"] in ("none", "seeding")):
                phase = "seed"
                limit = self._seed_limit(policy, row["uploaded_bytes"], row["downloaded_bytes"],
                                         row["seeding_seconds"])
                if limit:
                    self._halt_seed(row, limit)
                    continue
            else:
                continue
            if counts[phase] < QUOTAS[phase]:
                yield row, phase
                if task_id in self._active:
                    counts[phase] += 1

    def _dispatch(self):
        if self._proc is None or self._proc.poll() is not None:
            self._active.clear()
            self._clear_live()
            self._set_network(None)
        if self._publish_finished.is_set():
            self._publish_id = None
            self._publish_finished.clear()
        rows = self.repo.rows(DISPATCH_TASKS_SQL)
        self._dispatch_publish(rows)
        if time.monotonic() < self._worker_retry:
            return
        self._worker_retry = 0
        settings = self._settings()
        network_error = None
        try:
            config = build_network_policy(self.proxy_fn(), settings)
        except MediaError as exc:
            network_error = self._error(exc)
            config = {"networkEnabled": False, "enableDht": False, "proxy": None}
        if self._network is not None and self._network != config:
            self._reset_worker(checkpoint=not network_error)
        for row, phase in self._candidates(rows):
            if network_error and not (phase == "metadata" and row["source_kind"] == "file"):
                if row["error_code"] != network_error[0]:
                    self._update(row["id"], error_code=network_error[0], error_message=network_error[1])
                continue
            if self._network is None:
                try:
                    self.call("configure", config)
                    self._set_network(config)
                except (RuntimeError, OSError) as exc:
                    self._worker_retry = time.monotonic() + 3
                    code = "TOOLS_MISSING" if not (self.root / "extensions" / "torrent" / VERSION).is_dir() else "SESSION_ERROR"
                    self._update(row["id"], error_code=code, error_message="磁力工具无法启动，请检查扩展包")
                    LOG.warning("磁力工具无法启动（%s）", type(exc).__name__)
                    break
            self._attach(row, phase)
            if self._proc is None:
                break
        for row in rows:
            active = self._active.get(row["id"])
            if (active and active["phase"] == "metadata"
                    and time.monotonic() - active["started"] >= METADATA_TIMEOUT_SECONDS):
                if self._live.get(row["id"], {}).get("proxyError"):
                    active["started"] = time.monotonic()
                    continue
                self._update(row["id"], content_state="failed", error_code="METADATA_TIMEOUT",
                             error_message="获取磁力清单超时，请检查 Tracker、代理和可用节点")
                self._drop(row)
                self._request_dispatch()

    def _loop(self):
        with self.state_lock:
            for row in self.repo.rows("SELECT * FROM torrent_publish_intents"):
                try:
                    self.publisher.recover_intent(row)
                except (OSError, MediaError, ValueError, KeyError) as exc:
                    code, message = self._error(exc)
                    self._update(row["task_id"], content_state="failed", error_code=code, error_message=message)
        next_scan = time.monotonic()
        while not self._stopping.is_set():
            self._wake.clear()
            try:
                with self.state_lock:
                    events_changed_queue = self._consume_events()
                    if (events_changed_queue or self._dispatch_requested.is_set()
                            or time.monotonic() >= next_scan):
                        self._dispatch_requested.clear()
                        self._dispatch()
                        now = time.monotonic()
                        next_scan = min(now + DISPATCH_FALLBACK_SECONDS, self._worker_retry or float("inf"))
                        if now >= self._worker_retry:
                            for active in self._active.values():
                                if active["phase"] == "metadata":
                                    next_scan = min(next_scan, active["started"] + METADATA_TIMEOUT_SECONDS)
            except Exception as exc:
                LOG.warning("磁力调度未完成（%s）", type(exc).__name__)
                next_scan = time.monotonic() + DISPATCH_FALLBACK_SECONDS
            self._wake.wait(max(0, next_scan - time.monotonic()))

    def close(self):
        self._stopping.set()
        self._wake.set()
        recovery = self._recovery
        if recovery is not None:
            recovery.join()
        if self._dispatcher is not None:
            self._dispatcher.join()
        if self._publishing is not None:
            self._publishing.join()
        with self.state_lock:
            self._reset_worker(checkpoint=True)
            with self._resume_lock:
                self._closed.set()
