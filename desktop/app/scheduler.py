"""Dispatch queue work outside the GUI thread and compare every attempt on write."""
import logging
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from pathlib import Path
from uuid import UUID

from shared.engine.contracts import ERRORS
from shared.engine.errors import MediaError, describe

from .config import DEFAULT_DOWNLOAD_FOLDER, data_dir, media_tool
from .publish import publish
from .repository import ACTIVE, FINISHED, PARSE_OPERATIONS, Conflict
from .worker_host import WorkerHost, fetch_cover

LIMITS = {"parse": 2, "download": 2, "convert": 1}
RETRY_DELAYS = (2, 8, 30)
RUN_STATES = {"parse": "probing", "download": "downloading", "convert": "converting"}
STOPS = {"pausing": "pause", "cancelling": "cancel"}
LOG = logging.getLogger("shiying.queue")


def category(operation):
    return {"download_and_convert": "download", "download_file": "download", "convert_local": "convert"}.get(operation, "parse")


def selection(item, options):
    choices = {key: options[key] for key in ("presetId", "advanced", "cover", "destination") if key in options}
    video, audio = item["defaultVideo"], item["defaultAudio"]
    quality = options.get("quality", "best")
    if quality != "best":
        qualities = item["qualities"]
        match = next((f for f in qualities if f["id"] == quality), None)
        if match is None and quality.rstrip("p").isdigit():
            ceiling = int(quality.rstrip("p"))
            match = next((f for f in qualities if 0 < f["height"] <= ceiling), None)
        if match is None:
            raise MediaError("FORMAT_CHANGED")
        video = match["id"]
    audio_choice = options.get("audio", "original")
    if audio_choice != "original":
        match = next((a for a in item["audioTracks"]
                      if audio_choice in (a["id"], a["language"])), None)
        if not match:
            raise MediaError("FORMAT_CHANGED")
        audio = match["id"]
    return choices | {"title": item["title"], "videoId": video, "audioId": audio,
                      "coverPath": item.get("localCover")}


class Scheduler:
    def __init__(self, repo, make_payload, notify=lambda *_: None, *, host=None,
                 data=None, ffprobe=None, auto=None, maintenance=lambda: None, autostart=True):
        self.repo, self.make_payload, self.notify = repo, make_payload, notify
        self.data = data_dir(data)
        self.ffprobe = media_tool("ffprobe") if ffprobe is None else ffprobe
        self.host = host or WorkerHost(self.data)
        self.auto = auto
        self.maintenance = maintenance
        self.stop_dispatch = threading.Event()
        self.force = threading.Event()
        self.wake = threading.Event()
        self.lock = threading.RLock()
        self.running = {}
        self.removing = set()
        # Extra workers can briefly wait for the encode gate or commit a finished output.
        self.pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="media")
        self.thread = threading.Thread(target=self._loop, name="scheduler", daemon=True)
        if autostart:
            self.thread.start()

    def _loop(self):
        while not self.stop_dispatch.is_set():
            try:
                self.dispatch()
            except Exception as exc:
                LOG.error("调度未完成：%s", type(exc).__name__)
            self.wake.wait(.2)
            self.wake.clear()

    def dispatch(self):
        self.maintenance()
        with self.lock:
            if self.auto:
                self.auto.files.sweep()
            for row in self.repo.candidates():
                if self.stop_dispatch.is_set() or len(self.running) >= 8:
                    return
                if row["id"] in self.running:
                    continue
                group = category(row["operation"])
                if sum(slot == group for slot in self.running.values()) >= LIMITS[group]:
                    continue
                if self.auto:
                    candidate = self.repo.job(row["id"])
                    if candidate and candidate["origin"] == "automation":
                        self.auto.before_claim(candidate)
                claimed = self.repo.claim(row["id"], RUN_STATES[group], self.auto.claim if self.auto else None)
                if claimed:
                    self.running[row["id"]] = group
                    self.pool.submit(self._run, claimed)

    def _run(self, row):
        job, attempt = row["id"], row["attempt"]
        operation = row["operation"]
        automatic = row["origin"] == "automation"
        metadata = []
        last_ui, last_disk, last_stage = 0., 0., None

        def command():
            return STOPS.get(self.repo.job(job)["state"])

        def report(kind, data):
            nonlocal last_ui, last_disk, last_stage
            if command():
                return
            if kind == "metadata":
                metadata.extend(data["items"])
            elif kind == "checkpoint":
                self.repo.checkpoint(job, attempt, data)
                if data["stage"] == "convert" and operation == "download_and_convert":
                    self.repo.change(job, attempt, state="waiting_convert", stage="waiting_convert",
                                     details={"percent": None}, expected=ACTIVE[:3])
                    with self.lock:
                        self.running[job] = "waiting"
                    self.wake.set()
                    self.notify("changed", None)
            elif kind == "progress":
                now, stage = time.monotonic(), data["stage"]
                state = {"download": "downloading", "convert": "converting"}.get(stage)
                if now - last_disk >= 1 or last_stage != stage:
                    self.repo.change(job, attempt, state=state, stage=stage, details=data,
                                     expected=ACTIVE[:3] + ("waiting_convert",))
                    last_disk, last_stage = now, stage
                if not automatic and now - last_ui >= .25:
                    self.notify("progress", (job, data | {"attempt": attempt}))
                    last_ui = now

        try:
            self.notify("changed", None)
            payload = self.make_payload(row)
            kind, result = self.host.run(job, attempt, payload, report, command, self.force)
            if command() or kind == "done" and result["state"] != "completed":
                state = "cancelled" if command() == "cancel" or result.get("state") == "cancelled" else "paused"
                if automatic:
                    self.auto.stopped(row, state)
                else:
                    self.repo.change(job, attempt, state=state, stage=state)
            elif automatic:
                if kind == "error":
                    self.auto.fail(row, result, metadata, retry=not self.stop_dispatch.is_set())
                elif operation in ("probe_url", "probe_file"):
                    self.auto.preview_done(row, payload, metadata, result["result"])
                else:
                    self.auto.publish(row, result["result"])
            elif kind == "error":
                self._fail(row, result)
            elif operation in ("probe_url", "probe_local"):
                self._preview(row, payload, metadata)
            elif operation == "probe_file":
                preview = {key: result["result"][key]
                           for key in ("filename", "sizeBytes", "supportsMultiThread") if key in result["result"]}
                self.repo.change(job, attempt, state="completed", stage="completed", details={"filePreview": preview})
                self.notify("file_preview", (row["source"], preview))
            elif operation == "test_connection":
                self.repo.change(job, attempt, state="completed", stage="completed")
                self.notify("connection", result["result"])
            else:
                self._publish(row, result["result"], payload.get("ffprobe", self.ffprobe))
        except Exception as exc:
            current = self.repo.job(job)["state"]
            stage = {"publishing": "publish", "converting": "convert", "waiting_convert": "convert",
                     "downloading": "download", "probing": "probe" if operation == "probe_local" else "extract"}
            error = describe(exc, stage.get(current, "ipc"), {})
            if automatic:
                self.auto.fail(row, error, metadata, retry=False)
            else:
                self._fail(row, error)
        finally:
            with self.lock:
                self.running.pop(job, None)
                if job in self.removing:
                    self.removing.discard(job)
                    try:
                        self.delete_job(job)
                    except Exception as exc:
                        LOG.error("任务未能从队列移除：%s", type(exc).__name__)
            self.wake.set()
            self.notify("changed", None)

    def delete_job(self, job_id):
        with self.lock, self.repo.lock:
            row = self.repo.job(job_id)
            if row is None:
                return
            if row["origin"] == "automation":
                raise Conflict("自动化订单使用独立清理入口")
            if job_id in self.running:
                self.removing.add(job_id)
                try:
                    self.repo.action(job_id, "cancel")
                except Conflict:
                    # Publishing is already committing a user file. Let it finish.
                    pass
            else:
                if self.repo.delete_job(job_id):
                    self._discard_work(row)
        self.wake.set()
        self.notify("changed", None)

    def clear_finished_jobs(self, group=None):
        if group not in (None, "outputs", "parses"):
            raise ValueError("任务分组无效")
        with self.lock, self.repo.lock:
            snapshot = self.repo.snapshot()
            rows = {row["id"]: row for row in snapshot
                    if row["state"] in FINISHED and row["origin"] != "automation"
                    and (group is None or (row["operation"] in PARSE_OPERATIONS) == (group == "parses"))}
            excluded = {row["id"] for row in snapshot if row["id"] not in rows}
            self.removing.update(rows.keys() & self.running.keys())
            for job_id in self.repo.clear_finished_jobs(exclude=self.running.keys() | excluded):
                self._discard_work(rows[job_id])
        self.notify("changed", None)

    def _discard_work(self, row):
        job = row["id"]
        try:
            if str(UUID(job)) != job:
                return
            work = self.data.resolve() / "work" / job
            if not work.is_dir() or work.resolve() != work:
                return
            protected = [asset["path"] for asset in self.repo.rows("SELECT path FROM assets")]
            protected.extend(item["destination"] for item in self.repo.rows(
                "SELECT json_extract(options,'$.destination') AS destination FROM jobs"))
            protected.append(row["options"].get("destination"))
            if row["kind"] == "local":
                protected.append(self.repo.reference(row))
            if any(path and Path(path).resolve().is_relative_to(work) for path in protected):
                return
            shutil.rmtree(work)
        except (OSError, ValueError, RuntimeError) as exc:
            LOG.warning("私有临时文件夹未清理：%s", type(exc).__name__)

    def _preview(self, row, payload, items):
        job, attempt = row["id"], row["attempt"]
        remote = row["origin"] == "lan"
        for item in items:
            if self.force.is_set() or self.repo.job(job)["state"] in STOPS:
                break
            if item.get("covers") and (not remote or row["options"].get("cover") == "save"):
                item["localCover"] = fetch_cover(payload, item, self.data / "covers")
            # Never send the original signed URL out of the worker host.
            item.pop("covers", None)
        with self.repo.lock:
            state = self.repo.job(job)["state"]
            if state in STOPS:
                final = "paused" if state == "pausing" else "cancelled"
                self.repo.change(job, attempt, state=final, stage=final)
                return
            children = [(item, selection(item, row["options"])) for item in items
                        if remote and item["selected"]]
            self.repo.metadata(row, items, children)
            details = {"localProbe": items[0]["localProbe"]} if row["kind"] == "local" else None
            self.repo.change(job, attempt, state="completed", stage="completed", details=details)
        if not remote and row["kind"] == "url":
            self.notify("preview", (row["source"], row["kind"], row["label"], items))

    def _publish(self, row, result, ffprobe):
        job, attempt = row["id"], row["attempt"]
        if not self.repo.change(job, attempt, state="publishing", stage="publishing",
                                expected=("converting", "waiting_convert", "downloading")):
            state = "cancelled" if self.repo.job(job)["state"] == "cancelling" else "paused"
            self.repo.change(job, attempt, state=state, stage=state)
            return
        output = Path(result["path"]).resolve()
        if output.parent != (self.data / "work" / job).resolve():
            raise MediaError("DESTINATION")
        opts = row["options"]
        folder = opts.get("destination", str(self.data / DEFAULT_DOWNLOAD_FOLDER))
        title = opts.get("title", row["label"])
        if row["operation"] == "download_file":
            publish(self.repo, job, attempt, output, folder, result["filename"], ffprobe,
                    result["sha256"], file_mime=result["mime"], consume=True, signature=result.get("fileSignature"))
            return
        publish(self.repo, job, attempt, output, folder, title, ffprobe, result["sha256"],
                original_extension=result.get("originalExtension"), consume=True, signature=result.get("fileSignature"))
        if opts.get("cover") == "save" and opts.get("coverPath"):
            try:
                cover = Path(opts["coverPath"]).resolve()
                if cover.parent == (self.data / "covers").resolve():
                    publish(self.repo, job, attempt, cover, folder, title + "（封面）", ffprobe)
            except Exception as exc:
                LOG.warning("封面保存未完成：%s", type(exc).__name__)
                self.repo.change(job, attempt, details={"coverWarning": "封面没有保存，视频已保存。"})

    def _fail(self, row, error):
        job, attempt = row["id"], row["attempt"]
        record = self.repo.job(job)
        state = record["state"]
        code = error.get("code", "ENGINE")
        if state in STOPS:
            final = "paused" if state == "pausing" else "cancelled"
            self.repo.change(job, attempt, state=final, stage=final)
            return
        retries = record["retries"]
        if (row["operation"] != "download_file" and code in ("NETWORK", "SERVER", "RATE_LIMIT")
                and retries < len(RETRY_DELAYS) and not self.stop_dispatch.is_set()):
            delay = RETRY_DELAYS[retries]
            after = error.get("retryAfter", "")
            try:
                seconds = int(after) if after.isdigit() else parsedate_to_datetime(after).timestamp() - time.time()
                delay = max(delay, seconds)
            except (ValueError, OverflowError, TypeError):
                pass
            self.repo.change(job, attempt, state="retry_wait", stage="retry_wait", retries=retries + 1,
                             next_at=time.time() + delay, details={"errorCode": code},
                             expected=ACTIVE)
        else:
            message = error.get("message") or ERRORS.get(code, ERRORS["ENGINE"])["message"]
            debug = error.get("debug") or {"stage": error.get("stage", record["stage"]),
                                           "rawType": code, "rawSummary": message}
            changed = self.repo.change(job, attempt, state="failed", stage="failed",
                                       details={"errorCode": code, "errorMessage": message, "debug": debug},
                                       expected=ACTIVE)
            if changed and row["operation"] == "probe_file":
                self.notify("file_error", (row["source"], message))
            if changed and row["operation"] == "probe_url" and row["origin"] == "desktop":
                self.notify("preview_error", (message, debug))
        if row["operation"] == "test_connection":
            self.notify("connection", {"message": ERRORS.get(code, ERRORS["ENGINE"])["message"]})

    def shutdown(self, timeout=12):
        self.stop_dispatch.set()
        self.wake.set()
        deadline = time.monotonic() + timeout
        if self.thread.is_alive():
            self.thread.join(timeout)
        with self.lock:
            running = tuple(self.running)
        for job in running:
            try:
                self.repo.action(job, "pause")
            except Exception:
                pass
        while self.running and time.monotonic() < deadline:
            time.sleep(.05)
        self.force.set()
        self.pool.shutdown(wait=False, cancel_futures=True)
        forced_deadline = time.monotonic() + 2
        while self.running and time.monotonic() < forced_deadline:
            time.sleep(.05)
        if self.running or self.thread.is_alive():
            raise TimeoutError("后台任务未在停机时限内退出")
        self.pool.shutdown(wait=True)
