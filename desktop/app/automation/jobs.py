"""Admission, shared executions, and the service's transport-independent receipts."""
import json
import secrets
import time
from contextlib import ExitStack, contextmanager
from email.utils import parsedate_to_datetime
from threading import Condition

from shared.engine.contracts import ERRORS
from shared.engine.errors import MediaError, redact_diagnostic
from shared.engine.filenames import clean_name
from shared.engine.policy import X_HOSTS, parts

from ..repository import ACTIVE, READY, Conflict, dump, preview_snapshot, uid, utc
from ..worker_host import fetch_cover
from . import rules
from .store import AutoStore, count, instant

RUN_ACTIVE = ("queued", "running", "recovering")
JOB_TERMINAL = ("completed", "failed", "cancelled", "rejected")
MAX_RECOVERIES = 2
RETRY_DELAYS = (2, 8, 30)


def error_view(code, message=None):
    entry = ERRORS.get(code, ERRORS["ENGINE"])
    return {"code": code, "message": message or entry["message"], "retryable": entry["retryable"]}


def job_update(repo, db, row, state, details=None):
    db.execute("""UPDATE jobs SET state=?,stage=?,updated=?,next_at=0,version=version+1,
        details=? WHERE id=? AND attempt=?""",
               (state, state, utc(), dump(row["details"] | (details or {})), row["id"], row["attempt"]))
    repo._event(db, row["id"])


class AutoJobs:
    def __init__(self, repo, root, settings, cookies, clock=time.time):
        self.repo, self.settings, self.cookies, self.clock = repo, settings, cookies, clock
        self.files = AutoStore(repo, root, settings, clock)
        self.changed = Condition(repo.lock)
        self.fingerprint_key = None
        with repo.write() as db:
            db.execute("INSERT OR IGNORE INTO auto_keys(id,name,kind,created_at) VALUES (?,?,?,?)",
                       (rules.CONSOLE, "本机试跑", "console", clock()))
            db.execute("INSERT OR IGNORE INTO auto_security(id) VALUES ('x_credentials')")

    def _hash(self, domain, *parts):
        if self.fingerprint_key is None:
            with self.repo.lock:
                if self.fingerprint_key is None:
                    with self.repo.write() as db:
                        row = db.execute("SELECT digest FROM auto_security WHERE id='fingerprint'").fetchone()
                        if row:
                            raw = self.repo.unseal(row["digest"])
                        else:
                            raw = secrets.token_hex(32)
                            db.execute("INSERT INTO auto_security(id,digest) VALUES ('fingerprint',?)", (self.repo.seal(raw),))
                    self.fingerprint_key = bytes.fromhex(raw)
        return rules.fingerprint(self.fingerprint_key, domain, *parts)

    def credential_epoch(self):
        return self.repo.one("SELECT epoch FROM auto_security WHERE id='x_credentials'")["epoch"]

    def advance_credentials(self):
        with self.repo.write() as db:
            db.execute("UPDATE auto_security SET epoch=epoch+1 WHERE id='x_credentials'")

    def _key(self, db, key):
        if not db.execute("SELECT 1 FROM auto_keys WHERE id=? AND revoked_at IS NULL", (key,)).fetchone():
            raise PermissionError

    def run(self, batch):
        return self.repo.one("SELECT * FROM auto_runs WHERE batch_id=?", (batch,))

    def _run_jobs(self, run):
        return [self.repo.job(row["id"]) for row in self.repo.rows("""SELECT j.id FROM jobs j
            JOIN sources s ON s.id=j.source WHERE s.batch=? ORDER BY j.rowid DESC""", (run["batch_id"],))]

    def _rate(self, db, now, key, caller, settings):
        limits = (
            ("requestsPerMinute", "", ()),
            ("keyPerMinute", " AND key_id=?", (key,)),
            ("callerPerMinute", " AND key_id=? AND caller_hash=?", (key, caller)),
        )
        waits = []
        for name, where, args in limits:
            # Both order types spend from the same global, key and caller budgets.
            values = (now - 60, *args)
            condition = " WHERE created_at>?" + where
            rows = db.execute("SELECT created_at FROM auto_requests" + condition +
                              " UNION ALL SELECT created_at FROM torrent_bot_requests" + condition +
                              " ORDER BY created_at", values * 2).fetchall()
            if len(rows) >= settings[name]:
                waits.append(rows[len(rows) - settings[name]][0] + 60 - now)
        if waits:
            exc = MediaError("RATE_LIMIT")
            exc.retry_after = max(1, int(max(waits) + .999))
            raise exc

    def rate_torrent_request(self, key, guard):
        caller = self._hash("caller", key, "")
        with self.repo.write() as db:
            now = self.clock()
            self._key(db, key)
            db.execute("DELETE FROM torrent_bot_requests WHERE created_at<=?", (now - 60,))
            self._rate(db, now, key, caller, guard)
            db.execute("INSERT INTO torrent_bot_requests VALUES (?,?,?)", (now, key, caller))

    def _reuse(self, db, scope, reuse_hash, guard, spec, now):
        if not guard["reuseSeconds"]:
            return None
        candidates = db.execute("""SELECT * FROM auto_runs WHERE scope_hash=? AND reuse_hash=?
            AND state='ready' AND ready_at>=? AND expires_at>? ORDER BY ready_at DESC,id""",
                                (scope, reuse_hash, now - guard["reuseSeconds"], now)).fetchall()
        for run in candidates:
            if run["ready_at"] + guard["ttlMinutes"] * 60 <= now:
                continue
            assets = self.files.assets(run["id"])
            if ((spec["action"] == "deliver" and not any(a["role"] == "content" for a in assets))
                    or any(not self.files.intact(a) for a in assets)):
                self.files.mark_delete(db, run["id"])
                continue
            if any(a["role"] == "content" and (a["size_bytes"] > spec["targetBytes"]
                   or a["duration_ms"] and a["duration_ms"] > guard["maxDurationSeconds"] * 1000)
                   for a in assets):
                continue
            preview = json.loads(run["preview_json"] or "{}")
            durations = [item.get("durationMs") for item in preview.get("items", ()) if item.get("selected")]
            if spec["action"] == "deliver" and any(
                    d and d > guard["maxDurationSeconds"] * 1000 for d in durations):
                continue
            if spec["action"] == "inspect" and json.loads(run["guard_json"])["maxDurationSeconds"] != guard["maxDurationSeconds"]:
                continue
            return run
        return None

    def submit(self, action, body, key, idem, *, require_media=None):
        url, spec, caller, idem, wait = rules.request(action, body, idem)
        caller = self._hash("caller", key, caller)
        body_hash = self._hash("order", url, spec, caller)
        identity = uid()
        with self.repo.write() as db:
            db.execute("BEGIN IMMEDIATE")
            now = self.clock()
            self._key(db, key)
            if idem:
                old = db.execute("SELECT id,body_hash FROM auto_requests WHERE key_id=? AND idem=?", (key, idem)).fetchone()
                if old:
                    if old["body_hash"] != body_hash:
                        raise Conflict("幂等键对应的请求参数已变化")
                    return old["id"], wait
            if require_media and action == "deliver" and spec["sourceType"] == "media":
                require_media()
            guard = self.settings.automation()
            if not guard["accepting"]:
                raise MediaError("INTAKE_PAUSED")
            if not self.files.safe():
                raise MediaError("DESTINATION")
            if (size := spec.pop("maxSizeMb")) is not None and size > guard["maxSizeMb"]:
                raise MediaError("PARAMETER")
            target = (size or guard["maxSizeMb"]) * rules.MB
            spec["targetBytes"] = target
            self._rate(db, now, key, caller, guard)
            host = parts(url).hostname
            cookie_text = self.cookies() if host in X_HOSTS else None
            epoch = self.credential_epoch() if cookie_text else None
            scope = self._hash("scope", "public") if epoch is None else self._hash("scope", key, epoch)
            reuse_hash = self._hash("spec", url, spec, rules.POLICY_VERSION)
            spec_hash = self._hash("active-spec", reuse_hash, guard["maxDurationSeconds"])
            run = self._reuse(db, scope, reuse_hash, guard, spec, now)
            reused = run is not None
            if not run:
                run = db.execute("""SELECT * FROM auto_runs WHERE scope_hash=? AND spec_hash=?
                    AND state IN ('queued','running','recovering')""", (scope, spec_hash)).fetchone()
            if not run:
                batch = self.repo.insert_batch(db, {})
                run_id = uid()
                db.execute("""INSERT INTO auto_runs(id,batch_id,scope_hash,spec_hash,reuse_hash,spec_json,
                    guard_json,state,created_at,credential_epoch) VALUES (?,?,?,?,?,?,?,'queued',?,?)""",
                           (run_id, batch, scope, spec_hash, reuse_hash, dump(spec), dump(guard), now, epoch))
                kind = "file" if spec["sourceType"] == "file" else "url"
                self.repo.insert_inputs(db, batch, [(kind, host, url)], {})
            else:
                run_id = run["id"]
            state = "completed" if reused else "queued"
            db.execute("""INSERT INTO auto_requests(id,key_id,caller_hash,idem,body_hash,action,run_id,
                state,reused,created_at,finished_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                       (identity, key, caller, idem, body_hash, action, run_id, state, int(reused),
                        now, now if reused else None))
            count(db, now, "accepted")
            if reused:
                db.execute("UPDATE auto_runs SET reuse_count=reuse_count+1 WHERE id=?", (run_id,))
                count(db, now, "reused")
                count(db, now, "completed")
        return identity, wait

    def before_claim(self, row):
        run = self.run(row["batch"])
        if run and run["state"] in RUN_ACTIVE:
            spec = json.loads(run["spec_json"])
            budget = rules.work_budget(row["operation"], spec["targetBytes"])
            additional = max(0, budget - run["reserved_bytes"])
            quota = self.settings.automation()["tempQuotaMb"] * rules.MB
            if additional and budget <= quota and self.files.usage() + additional > quota:
                self.files.sweep(force=True, reserve=additional)

    def claim(self, db, row):
        if row["origin"] != "automation":
            return True
        run = self.run(row["batch"])
        if run["state"] not in RUN_ACTIVE:
            return False
        settings = self.settings.automation()
        if db.execute("SELECT count(*) FROM auto_runs WHERE state IN ('running','stopping') "
                      "AND claim_caller IS NOT NULL AND id<>?", (run["id"],)).fetchone()[0] >= settings["maxConcurrent"]:
            return False
        caller = db.execute("""SELECT q.caller_hash FROM auto_requests q JOIN auto_keys k ON k.id=q.key_id
            WHERE q.run_id=? AND q.state='queued' AND k.revoked_at IS NULL
            AND (SELECT count(*) FROM auto_runs r WHERE r.state IN ('running','stopping')
                 AND r.claim_caller=q.caller_hash AND r.id<>q.run_id)<?
            ORDER BY q.created_at,q.id LIMIT 1""", (run["id"], settings["callerConcurrent"])).fetchone()
        if caller is None:
            if not db.execute("""SELECT 1 FROM auto_requests q JOIN auto_keys k ON k.id=q.key_id
                WHERE q.run_id=? AND q.state='queued' AND k.revoked_at IS NULL""", (run["id"],)).fetchone():
                self._terminal(db, run, row, "cancelled")
            return False
        spec = json.loads(run["spec_json"])
        budget = rules.work_budget(row["operation"], spec["targetBytes"])
        code = None
        if not self.files.safe():
            code = "DESTINATION"
        elif run["credential_epoch"] is not None and (run["credential_epoch"] != self.credential_epoch() or not self.cookies()):
            code = "CREDENTIAL_CHANGED"
        elif self.files.usage() + budget - run["reserved_bytes"] > settings["tempQuotaMb"] * rules.MB:
            code = "TEMP_FULL"
        if code:
            self._terminal(db, run, row, "failed", error_view(code))
            return False
        db.execute("UPDATE auto_runs SET state='running',reserved_bytes=?,claim_caller=? WHERE id=?",
                   (budget, caller[0], run["id"]))
        return True

    def payload(self, row):
        with self.repo.lock:
            run = self.run(row["batch"])
            spec, guard = json.loads(run["spec_json"]), json.loads(run["guard_json"])
            self.files.work(row["id"], create=True)
            payload = {"workDir": str(self.files.root / "work"), "remote": True, "allowFakeIp": True,
                       "automationLimits": {"targetBytes": spec["targetBytes"],
                                            "maxDurationMs": guard["maxDurationSeconds"] * 1000,
                                            "workBudgetBytes": run["reserved_bytes"]}}
            if run["credential_epoch"] is not None:
                text = self.cookies() if run["credential_epoch"] == self.credential_epoch() else None
                if not text:
                    raise MediaError("CREDENTIAL_CHANGED")
                payload.update(cookieText=text, cookieSites=["x.com", "twitter.com"])
            return payload

    def _preview_item(self, item, selected, reason):
        view = preview_snapshot(item)
        view.pop("localCover", None)
        # The adapter gets descriptive fields only. References and signed track URLs stay in the worker.
        for key in ("title", "author", "label"):
            if isinstance(view.get(key), str):
                view[key] = redact_diagnostic(view[key])[:240]
        return view | {"selected": selected, "eligible": reason is None, "reasonCode": reason}

    def preview_done(self, row, payload, metadata, result):
        run = self.run(row["batch"])
        spec, guard = json.loads(run["spec_json"]), json.loads(run["guard_json"])
        job = row["id"]
        selected = [item for item in metadata if item.get("selected")]
        if spec["mediaId"] is not None:
            selected = [item for item in metadata if item["id"] == spec["mediaId"]]
        picked = selected[0] if len(selected) == 1 else None
        file = None
        if not metadata and row["operation"] == "probe_file":
            file = {key: result[key] for key in ("filename", "extension", "mime", "sizeBytes", "supportsMultiThread")}
            file["filename"] = clean_name(file["filename"])[:240]
        items = [self._preview_item(item, item in selected, item.get("reasonCode")) for item in metadata]
        preview = {"items": items, "file": file}
        code, message, child = None, None, None
        if spec["action"] == "deliver":
            if file:
                if file["sizeBytes"] is not None and file["sizeBytes"] > spec["targetBytes"]:
                    code = "FILE_TOO_LARGE"
                else:
                    child = ("", "download_file", {"title": result["filename"]})
            elif picked is None:
                code = "FORMAT_CHANGED" if spec["mediaId"] is not None or not selected else "SELECTION_REQUIRED"
            elif code := picked.get("reasonCode"):
                if code == "DURATION_EXCEEDED" and picked.get("durationMs"):
                    message = (f'这段媒体长 {picked["durationMs"]/1000:g} 秒，'
                               f'当前只接收 {guard["maxDurationSeconds"]} 秒以内的媒体。')
            else:
                preset = spec["presetId"] or "mp4_chat"
                if not picked.get("defaultVideo") and preset in ("mp4_chat", "mp4_hd", "source_copy"):
                    preset = "audio_m4a"
                video = None if preset in ("audio_mp3", "audio_m4a") and picked.get("defaultAudio") else picked.get("defaultVideo")
                child = (picked["id"], "download_and_convert", {"title": picked["title"], "presetId": preset,
                         "audioId": picked.get("defaultAudio"), "videoId": video})
        covers = []
        deadline = time.monotonic() + 8
        for item in ([picked] if picked else metadata[:8]):
            if time.monotonic() >= deadline or self.repo.job(job)["state"] in ("cancelling", "pausing"):
                break
            if item.get("covers"):
                directory = self.files.work(job, create=True)
                path = fetch_cover(payload, item, directory)
                if path:
                    covers.append((item, path))
        now = self.clock()
        expires = now + self.settings.automation()["ttlMinutes"] * 60
        with self.repo.lock:
            current = self.repo.job(job)
            if current["attempt"] != row["attempt"]:
                return
            if current["state"] in ("cancelling", "pausing"):
                self.stopped(row, "cancelled" if current["state"] == "cancelling" else "paused")
                return
            if current["state"] != "probing":
                return
            with self.repo.write() as db:
                db.execute("UPDATE auto_runs SET preview_json=?,expires_at=? WHERE id=?",
                           (dump(preview), expires, run["id"]))
                staged = []
                seen = set()
                for item, path in covers:
                    if path in seen or db.execute("""SELECT 1 FROM auto_assets WHERE run_id=? AND media_id=?
                            AND role='cover' AND status IN ('staging','ready')""", (run["id"], item["id"])).fetchone():
                        continue
                    seen.add(path)
                    staged.append(self.files.prepare_asset(db, run, current | {"media": item["id"]},
                                                          path, "cover", item["title"], expires, {}))
            for asset in staged:
                try:
                    self.files.move(asset)
                except (MediaError, OSError):
                    with self.repo.write() as db:
                        db.execute("UPDATE auto_assets SET status='deleting' WHERE id=?", (asset["id"],))
            with self.repo.write() as db:
                for asset in staged:
                    db.execute("UPDATE auto_assets SET status='ready' WHERE id=? AND status='staging'", (asset["id"],))
                if child:
                    media, operation, options = child
                    self.repo._insert_job(db, row["source"], media, "automation", operation, options)
                    job_update(self.repo, db, current, "completed")
                    db.execute("UPDATE auto_runs SET state='queued',claim_caller=NULL WHERE id=?", (run["id"],))
                else:
                    self._terminal(db, run, current, "rejected" if code else "completed",
                                   error_view(code, message) if code else None)
            self.files.cleanup_work(job)
            self.files.sweep(force=True, protect=run["id"])
            self.changed.notify_all()

    def _terminal(self, db, run, row, state, error=None):
        now = self.clock()
        expires = now + self.settings.automation()["ttlMinutes"] * 60
        run_state = "ready" if state == "completed" else state
        db.execute("""UPDATE auto_runs SET state=?,ready_at=?,expires_at=?,reserved_bytes=0,
            claim_caller=NULL WHERE id=?""", (run_state, now if state == "completed" else None, expires, run["id"]))
        db.execute("UPDATE auto_assets SET expires_at=? WHERE run_id=? AND status='ready'", (expires, run["id"]))
        hits = db.execute("""UPDATE auto_requests SET state=?,finished_at=?,error_json=?
            WHERE run_id=? AND state IN ('queued','cancelling')""",
                          (state, now, dump(error) if error else None, run["id"])).rowcount
        if state in ("completed", "rejected", "failed"):
            count(db, now, state, hits)
        details = {"errorCode": error["code"], "errorMessage": error["message"]} if error else None
        job_update(self.repo, db, row, state, details)
        self.changed.notify_all()

    def fail(self, row, error, metadata=(), *, retry=False):
        with self.repo.lock:
            current = self.repo.job(row["id"])
            if current["attempt"] != row["attempt"] or current["state"] in JOB_TERMINAL:
                return
            run = self.run(row["batch"])
            code = error.get("code", "ENGINE")
            if current["state"] == "pausing":
                self.repo.change(row["id"], row["attempt"], state="paused", stage="paused")
                return
            cancelled = current["state"] == "cancelling" or run["state"] == "stopping"
            retries = current["retries"]
            if (retry and not cancelled and current["state"] != "publishing" and not metadata
                    and code in ("NETWORK", "SERVER", "RATE_LIMIT") and retries < len(RETRY_DELAYS)):
                delay = RETRY_DELAYS[retries]
                after = error.get("retryAfter", "")
                now = time.time()
                try:
                    delay = max(delay, int(after) if after.isdigit() else parsedate_to_datetime(after).timestamp() - now)
                except (ValueError, OverflowError, TypeError):
                    pass
                with self.repo.write() as db:
                    db.execute("UPDATE auto_runs SET state='queued',claim_caller=NULL WHERE id=?", (run["id"],))
                    job_update(self.repo, db, current, "retry_wait", {"percent": None, "errorCode": code})
                    db.execute("UPDATE jobs SET retries=?,next_at=? WHERE id=?",
                               (retries + 1, now + delay, row["id"]))
                return
            with self.repo.write() as db:
                if metadata and not cancelled:
                    preview = json.loads(run["preview_json"] or '{"items":[],"file":null}')
                    updated = {item["id"]: self._preview_item(item, True, item.get("reasonCode"))
                               for item in metadata}
                    preview["items"] = [updated.get(item["id"], item) for item in preview["items"]] or list(updated.values())
                    db.execute("UPDATE auto_runs SET preview_json=? WHERE id=?", (dump(preview), run["id"]))
                failure = None if cancelled else error_view(code)
                if failure and code == "DURATION_EXCEEDED" and metadata and metadata[0].get("durationMs"):
                    duration = metadata[0]["durationMs"] / 1000
                    maximum = json.loads(run["guard_json"])["maxDurationSeconds"]
                    failure["message"] = f"这段媒体长 {duration:g} 秒，当前只接收 {maximum} 秒以内的媒体。"
                final = "cancelled" if cancelled else "rejected" if code in rules.REJECTIONS else "failed"
                self._terminal(db, run, current, final, failure)
                db.execute("UPDATE auto_assets SET status='deleting' WHERE run_id=? AND status='staging'", (run["id"],))
            self.files.cleanup_work(row["id"])
            self.files.sweep(force=True)

    def publish(self, row, result):
        with self.repo.lock:
            job, attempt = row["id"], row["attempt"]
            if not self.repo.change(job, attempt, state="publishing", stage="publishing",
                                    expected=("converting", "waiting_convert", "downloading")):
                self.fail(row, {"code": "CANCELLED"})
                return
            current = self.repo.job(job)
            run = self.run(row["batch"])
            spec, guard = json.loads(run["spec_json"]), json.loads(run["guard_json"])
            expires = self.clock() + self.settings.automation()["ttlMinutes"] * 60
            if type(result.get("sizeBytes")) is not int or result["sizeBytes"] > spec["targetBytes"]:
                raise MediaError("SIZE_UNACHIEVABLE")
            title = result.get("filename") or row["options"]["title"]
            delivery = {"requestedPresetId": spec["presetId"], "effectivePresetId": result.get("effectivePresetId"),
                        "deliveryNote": result.get("deliveryNote")}
            if delivery["deliveryNote"] is None and delivery["effectivePresetId"] == "audio_m4a" and spec["presetId"] != "audio_m4a":
                delivery["deliveryNote"] = "原始条目只有音频，已输出 M4A。"
            with self.repo.write() as db:
                asset = self.files.prepare_asset(db, run, current, result["path"], "content", title, expires, result)
                if asset["size_bytes"] != result["sizeBytes"] or not asset["size_bytes"]:
                    raise MediaError("DAMAGED")
                if row["operation"] != "download_file" and (not asset["duration_ms"]
                        or asset["duration_ms"] > guard["maxDurationSeconds"] * 1000 + 500):
                    raise MediaError("DAMAGED")
                db.execute("UPDATE auto_runs SET result_json=? WHERE id=?", (dump(delivery), run["id"]))
            self.files.sweep(force=True, protect=run["id"])
            if self.files.usage() > self.settings.automation()["tempQuotaMb"] * rules.MB:
                raise MediaError("TEMP_FULL")
            self.files.move(asset)
            with self.repo.write() as db:
                db.execute("UPDATE auto_assets SET status='ready' WHERE id=?", (asset["id"],))
                self._terminal(db, run, current, "completed")
            self.files.cleanup_work(job)
            self.files.sweep(force=True, protect=run["id"])

    def cancel(self, job_id, key, *, admin=False):
        with self.repo.write() as db:
            db.execute("BEGIN IMMEDIATE")
            if not admin:
                self._key(db, key)
            order = db.execute("SELECT * FROM auto_requests WHERE id=? AND key_id=?", (job_id, key)).fetchone()
            if not order:
                raise KeyError(job_id)
            if order["state"] in ("cancelled", "cancelling"):
                return
            if order["state"] != "queued":
                raise Conflict("订单已进入终态")
            run = db.execute("SELECT * FROM auto_runs WHERE id=?", (order["run_id"],)).fetchone()
            row = next(iter(self._run_jobs(run)), None)
            if row and row["state"] == "publishing":
                raise Conflict("正在发布成品")
            others = db.execute("SELECT 1 FROM auto_requests WHERE run_id=? AND state='queued' AND id<>?",
                                (run["id"], job_id)).fetchone()
            if not others and row and row["state"] in ACTIVE:
                db.execute("UPDATE auto_requests SET state='cancelling' WHERE id=?", (job_id,))
                db.execute("UPDATE auto_runs SET state='stopping' WHERE id=?", (run["id"],))
                job_update(self.repo, db, row, "cancelling")
            else:
                db.execute("UPDATE auto_requests SET state='cancelled',finished_at=? WHERE id=?", (self.clock(), job_id))
                if not others and row:
                    self._terminal(db, run, row, "cancelled")
            self.changed.notify_all()

    def recover(self):
        with self.repo.lock:
            for run in self.repo.rows("SELECT * FROM auto_runs WHERE state IN ('running','queued','recovering','stopping')"):
                row = next(iter(self._run_jobs(run)), None)
                now = self.clock()
                if not row:
                    with self.repo.write() as db:
                        db.execute("UPDATE auto_runs SET state='failed',reserved_bytes=0,claim_caller=NULL WHERE id=?", (run["id"],))
                        db.execute("UPDATE auto_requests SET state='failed',finished_at=?,error_json=? "
                                   "WHERE run_id=? AND state IN ('queued','cancelling')",
                                   (now, dump(error_view("ENGINE")), run["id"]))
                    continue
                if run["state"] == "stopping" or row["state"] == "cancelling":
                    self.fail(row, {"code": "CANCELLED"})
                    with self.repo.write() as db:
                        db.execute("""UPDATE auto_requests SET state='cancelled',finished_at=?
                            WHERE run_id=? AND state='cancelling'""", (now, run["id"]))
                    continue
                if run["state"] == "queued" and row["state"] in READY:
                    continue
                staged = self.files.assets(run["id"], status="staging")
                content = next((a for a in staged if a["role"] == "content"), None)
                expired = run["expires_at"] is not None and run["expires_at"] <= now
                if content and run["result_json"] and not expired and self.files.safe():
                    try:
                        self.files.move(content)
                    except (OSError, MediaError):
                        pass
                    else:
                        with self.repo.write() as db:
                            db.execute("UPDATE auto_assets SET status='ready' WHERE id=?", (content["id"],))
                            self._terminal(db, run, row, "completed")
                        self.files.cleanup_work(row["id"])
                        continue
                with self.repo.write() as db:
                    for asset in staged:
                        db.execute("UPDATE auto_assets SET status='deleting' WHERE id=?", (asset["id"],))
                self.files.drain()
                with self.repo.write() as db:
                    # A failed intent whose destination is gone can be replaced on the next attempt.
                    db.execute("DELETE FROM auto_assets WHERE run_id=? AND status='deleted'", (run["id"],))
                    pending = db.execute("SELECT 1 FROM auto_assets WHERE run_id=? AND status='deleting'", (run["id"],)).fetchone()
                    if expired or pending or run["recovery_count"] >= MAX_RECOVERIES:
                        self._terminal(db, run, row, "failed", error_view("ASSET_EXPIRED" if expired else "ENGINE"))
                    else:
                        db.execute("""UPDATE auto_runs SET state='recovering',claim_caller=NULL,
                            recovery_count=recovery_count+1,result_json=NULL WHERE id=?""", (run["id"],))
                        job_update(self.repo, db, row, "queued")
                if staged:
                    self.files.cleanup_work(row["id"])
            for row in self.repo.rows("""SELECT j.id FROM jobs j JOIN sources s ON s.id=j.source
                    JOIN auto_runs a ON a.batch_id=s.batch WHERE j.state IN ('completed','failed','rejected','cancelled')"""):
                self.files.cleanup_work(row["id"])
            self.files.sweep(force=True)

    def stopped(self, row, state):
        if state == "cancelled":
            with self.repo.lock:
                self.fail(row, {"code": "CANCELLED"})
                with self.repo.write() as db:
                    db.execute("""UPDATE auto_requests SET state='cancelled',finished_at=?
                        WHERE run_id=(SELECT id FROM auto_runs WHERE batch_id=?) AND state='cancelling'""",
                               (self.clock(), row["batch"]))
        else:
            self.repo.change(row["id"], row["attempt"], state="paused", stage="paused")

    def _receipt_asset(self, asset):
        return {"assetId": asset["id"], "title": asset["title"],
                "sizeBytes": asset["size_bytes"], "extension": asset["extension"], "mime": asset["mime"],
                "durationSeconds": asset["duration_ms"] / 1000 if asset["duration_ms"] else None,
                "sha256": asset["sha256"], "localPath": str(self.files.asset_path(asset, exists=False)),
                "assetExpiresAt": instant(asset["expires_at"]), "downloadUrl": None, "linkExpiresAt": None}

    def _view(self, order, *, verify_digest=True):
        run = self.repo.one("SELECT * FROM auto_runs WHERE id=?", (order["run_id"],))
        state = order["state"]
        now = self.clock()
        error = json.loads(order["error_json"] or "null")
        expired = run["state"] == "expired" or run["expires_at"] is not None and run["expires_at"] <= now
        assets = [a for a in self.files.assets(run["id"]) if a["expires_at"] > now
                  and self.files.intact(a, verify_digest=verify_digest)]
        covers = {a["media_id"]: self._receipt_asset(a) for a in assets if a["role"] == "cover"}

        def cover(media):
            asset = covers.get(media, {})
            return {"coverPath": asset.get("localPath"), "coverUrl": None,
                    "coverExpiresAt": asset.get("assetExpiresAt")}

        row = next(iter(self._run_jobs(run)), None)
        stage, percent = state, None
        if state == "queued" and row:
            state = {"paused": "paused", "queued": "queued", "retry_wait": "queued"}.get(row["state"], "running")
            stage = {"probing": "probe", "downloading": "download", "converting": "convert",
                     "publishing": "publish", "extract": "probe"}.get(row["stage"], row["stage"])
            percent = row["details"].get("percent")
        preview = json.loads(run["preview_json"] or "null") if order["state"] not in ("cancelled", "cancelling") else None
        if preview:
            views = []
            for item in preview["items"]:
                views.append({key: item.get(key) for key in ("index", "title", "author", "selected",
                                                            "eligible", "reasonCode", "qualities")}
                             | {"mediaId": item["id"], "durationSeconds": item["durationMs"] / 1000
                                if item.get("durationMs") else None} | cover(item["id"]))
            first = next((item for item in views if item["selected"]), views[0] if views else {})
            preview = ({"items": views, "file": preview["file"],
                        "title": first.get("title") or (preview["file"] or {}).get("filename"),
                        "author": first.get("author"), "durationSeconds": first.get("durationSeconds")}
                       | cover(first.get("mediaId")))
        result = None
        if state == "completed":
            percent = 100
            if order["action"] == "deliver":
                content = [self._receipt_asset(a) | cover(a["media_id"]) for a in assets if a["role"] == "content"]
                if expired or not content:
                    error, percent = error_view("ASSET_EXPIRED"), None
                else:
                    result = json.loads(run["result_json"]) | {"assets": content}
        summary = error["message"] if error else "已复用有效成品" if order["reused"] else ""
        return {"jobId": order["id"], "action": order["action"], "state": state, "stage": stage,
                "percent": percent, "updatedAt": (instant(order["finished_at"]) or
                                                  (row and row["updated"]) or instant(order["created_at"])),
                "reused": bool(order["reused"]), "preview": preview, "result": result, "error": error,
                "diagnostic": {"stage": stage, "summary": summary, "traceId": order["id"], "details": []}}

    def get(self, job_id, key, wait=0):
        deadline = time.monotonic() + wait
        with self.changed:
            while True:
                self._key(self.repo.db, key)
                order = self.repo.one("SELECT * FROM auto_requests WHERE id=? AND key_id=?", (job_id, key))
                if not order:
                    raise KeyError(job_id)
                remain = deadline - time.monotonic()
                if order["state"] != "queued" or remain <= 0:
                    return self._view(order)
                self.changed.wait(remain)

    def list_assets(self, *, verify_digest=True):
        with self.repo.lock:
            return [self._receipt_asset(asset) | {"role": asset["role"], "runId": asset["run_id"],
                    "reuseCount": self.repo.one("SELECT reuse_count FROM auto_runs WHERE id=?", (asset["run_id"],))["reuse_count"]}
                    for asset in self.files.assets() if asset["expires_at"] > self.clock()
                    and self.files.intact(asset, verify_digest=verify_digest)]

    @contextmanager
    def open_for_job(self, job_id, key, asset_id):
        with ExitStack() as lease:
            with self.repo.lock:
                self._key(self.repo.db, key)
                order = self.repo.one("""SELECT run_id,state FROM auto_requests WHERE id=? AND key_id=?
                    AND state IN ('queued','completed','rejected','failed')""", (job_id, key))
                if not order:
                    raise KeyError(job_id)
                opened = lease.enter_context(self.files.open_asset(asset_id, run_id=order["run_id"]))
            yield opened

