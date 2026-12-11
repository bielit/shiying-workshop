"""Own the persistent queue, media workers, preferences and phone listener."""
import json
import logging
import os
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from threading import Event, RLock, Thread
from urllib.parse import urlsplit
from uuid import uuid4

from shared.engine.contracts import ERRORS
from shared.engine.errors import MediaError, redact_diagnostic
from shared.engine.ipc import RULES, validate
from shared.engine.policy import X_HOSTS, links, parse_cookies, parts
from shared.engine.presets import source_copy_needs_tools
from shared.engine.runtime_paths import read_product_version
from shared.engine.transport import Transport, proxy_url

from .automation.auth import AutoAuth
from .automation.jobs import AutoJobs, JOB_TERMINAL
from .automation.rules import CONSOLE, MB
from .automation.store import instant
from .config import (CLOSE_MODES, DEFAULTS, OPEN_MODES, THEME_MODES, TORRENT_DEFAULTS, Settings, data_dir,
                     torrent_settings)
from .lan.pairing import Pairing
from .lan.server import LanServer, Network, private_networks
from .media_tools import MediaTools
from .platform_runtime import secret_store
from .repository import ACTIVE, READY, Conflict, Repository, utc
from .scheduler import Scheduler
from .torrent_manager import TorrentManager
from .torrent_tools import TorrentTools
from .update_check import check_latest_release

LOG = logging.getLogger(__name__)
EVENT_LIMIT = 256
JOB_FIELDS = ("id", "source", "state", "stage", "attempt", "operation", "label")
DETAIL_FIELDS = ("percent", "receivedBytes", "totalBytes", "threads", "bytesPerSecond", "etaSeconds",
                 "strategy", "pauseReason", "errorCode", "errorMessage", "debug", "coverWarning", "localProbe")
ADMIN_STAGES = frozenset({
    "queued", "running", "paused", "cancelling", "cancelled", "completed", "rejected", "failed",
    "probing", "probe", "extract", "download", "downloading", "waiting_convert", "converting", "convert",
    "publishing", "publish", "retry_wait", "pausing", "connect", "connection",
})


def output_options(operation, options):
    tracks = ("audioIndex",) if operation == "convert_local" else ("videoId", "audioId")
    return {key: options[key] for key in ("presetId", "advanced", *tracks) if key in options}


def cookie_text(jar):
    rows = ["# Netscape HTTP Cookie File"]
    for entry in jar:
        tag = "#HttpOnly_" if entry.has_nonstandard_attr("HttpOnly") else ""
        rows.append("\t".join((tag + entry.domain, "TRUE" if entry.domain_initial_dot else "FALSE",
                               entry.path, "TRUE" if entry.secure else "FALSE", str(entry.expires or 0),
                               entry.name, entry.value)))
    return "\n".join(rows) + "\n"


class EngineService:
    def __init__(self, root, *, settings=None, repo=None, secrets=None, host=None, autostart=True,
                 clock=time.time, allow_fake_ip=True):
        self.root = data_dir(root)
        self.clock = clock
        self.auto_http = None
        self.allow_fake_ip = allow_fake_ip
        self.product = read_product_version()
        self.instance_id = str(uuid4())
        self.revision = 0
        self.state_lock = RLock()
        self.sync_lock = RLock()
        self.events = deque(maxlen=EVENT_LIMIT)
        self.last_snapshot = None
        self.sync_database = None
        self.asset_scan = None
        self.stop_asset_scan = Event()
        self.settings = settings if settings is not None else Settings(self.root / "settings.json")
        self.secrets, transform = secrets if secrets is not None else secret_store(self.root / "secrets")
        self.media = MediaTools(self.root, self.proxy)
        self.repo = repo if repo is not None else Repository(
            self.root / "queue.sqlite3", lambda value: transform(value.encode("utf-8")),
            lambda value: transform(value, decrypt=True).decode("utf-8"))
        try:
            self.auto_auth = AutoAuth(self.repo, clock)
            legacy_assets = self.repo.recover(defer_legacy=True)
            self.automation = AutoJobs(self.repo, self.root, self.settings, self.filtered_cookies, clock)
            with self.repo.write() as db:
                db.execute("CREATE TABLE IF NOT EXISTS auto_queue_hidden (id TEXT PRIMARY KEY)")
            self.automation.recover()
            LOG.info("任务库恢复完成")
            self.pairing = Pairing(self.repo, transform, lambda value: transform(value, decrypt=True))
            self.lan = LanServer(self.repo, self.pairing, lambda: self.settings.get("destination"))
            self.torrents = TorrentManager(self.root, self.repo, settings=self.settings, proxy_fn=self.proxy,
                                           destination_guard=self.automation.files.check_destination,
                                           clock=clock, autostart=autostart)
            self.torrent_tools = TorrentTools(
                self.root, self.proxy, lifecycle_lock=self.torrents.lifecycle_lock,
                before_replace=self._stop_torrent_worker_for_tools)
            self.scheduler = Scheduler(self.repo, self.payload, self.notify, host=host, data=self.root,
                                       auto=self.automation, maintenance=self.auto_auth.prune_login_limits,
                                       autostart=autostart)
            self.torrents.recover()
            if legacy_assets:
                self.asset_scan = Thread(target=self.repo.verify_asset_fingerprints,
                                         args=(legacy_assets, self.stop_asset_scan),
                                         name="asset-fingerprints", daemon=True)
                self.asset_scan.start()
        except BaseException:
            if repo is None:
                self.repo.close()
            raise
        self.owns_repo = repo is None

    def proxy(self):
        with self.settings.lock:
            mode = self.settings.get("proxyMode")
            proxy = {"mode": mode}
            if mode == "manual":
                proxy["url"] = self.secrets.read("proxy.dpapi") or self.settings.get("proxyAddress")
            return proxy

    def check_update(self):
        return check_latest_release(self.product["version"], **self.proxy(), allow_fake_ip=self.allow_fake_ip)

    def media_busy(self, rows=None):
        if rows is None:
            rows = self.repo.snapshot()
        return any(row["state"] in ACTIVE and (
            row["operation"] in ("probe_local", "convert_local", "download_and_convert")
            or row["origin"] == "automation" and row["operation"] in ("probe_url", "probe_file"))
                   for row in rows)

    def media_status(self, rows=None):
        return self.media.status(busy=self.media_busy(rows))

    def require_media(self):
        if not self.media.status()["ready"]:
            raise MediaError("MEDIA_TOOLS_MISSING")

    def uninstall_media(self):
        with self.scheduler.lock, self.repo.lock:
            self.media.uninstall(busy=self.media_busy())

    def torrent_tools_status(self):
        with self.torrents.lifecycle_lock:
            return self.torrent_tools.status(busy=self.torrents.busy())

    def _stop_torrent_worker_for_tools(self):
        if self.torrents.busy():
            raise Conflict("磁力任务正在使用扩展包")
        self.torrents.stop_worker()

    def uninstall_torrent_tools(self):
        with self.torrents.lifecycle_lock:
            self.torrent_tools.uninstall(busy=self.torrents.busy(),
                                         before_remove=self.torrents.stop_worker)

    def notify(self, kind, value):
        if kind == "changed":
            return
        with self.state_lock:
            self.revision += 1
            self.events.append({"revision": self.revision, "kind": kind, "value": value})

    def lan_state(self, devices=None):
        with self.lan.lock, self.pairing.lock:
            running = self.lan.running()
            code = self.pairing.code
            deadline = self.pairing.deadline
            valid = bool(running and code and self.pairing.attempts < 5 and self.pairing.clock() < deadline)
            return {"running": running, "address": self.lan.network.address if running else "",
                    "port": self.lan.port if running else None, "code": code if valid else None,
                    "deadline": deadline if valid else 0,
                    "devices": self.pairing.devices() if devices is None else devices}

    @staticmethod
    def job_view(row):
        return {key: row[key] for key in JOB_FIELDS} | {
            "options": {key: row["options"][key] for key in ("title", "presetId") if key in row["options"]},
            "details": {key: row["details"][key] for key in DETAIL_FIELDS if key in row["details"]},
            "filename": row["details"].get("filePreview", {}).get("filename", ""),
        }

    def home_view(self, history, jobs):
        previews = [[row["source"], "url", row["label"], json.loads(row["items"])] for row in reversed(history)]
        desktop_jobs = [row for row in jobs if row["origin"] == "desktop"]
        row = max((row for row in desktop_jobs if row["operation"] == "probe_file"
                   and row["state"] == "completed" and "filePreview" in row["details"]),
                  key=lambda row: row["updated"], default=None)
        file = None
        if row:
            file = ["file_preview", [row["source"], row["details"]["filePreview"]]]
        error = self.repo.latest_preview_error(history, {row["id"]: row for row in jobs})
        return {"previews": previews, "file": file, "error": error}

    def _sync_database_view(self):
        with self.repo.lock:
            version = self.repo.db.total_changes, self.torrents.view_revision
            now = utc()
            if self.sync_database is not None:
                cached_version, observed, expires, result = self.sync_database
                if version == cached_version and now >= observed and (expires is None or now < expires):
                    self.sync_database = cached_version, now, expires, result
                    return result
            rows = self.repo.snapshot()
            history = self.repo.recent_parses(include_items=True)
            devices = self.pairing.devices(now=now)
            view = {
                "jobs": [self.job_view(row) for row in rows if row["origin"] != "automation"],
                "assets": {key: self.repo.assets(key) for key in ("media", "file")},
                "history": [{key: value for key, value in row.items() if key != "items"} for row in history],
                "home": self.home_view(history, rows),
                "torrentSummary": self.torrents.active_counts(),
                "torrentJobs": self.torrents.jobs(),
                "torrentCollections": self.torrents.list_collections(check=False),
            }
            result = view, devices, self.media_busy(rows), self.torrents.busy()
            self.sync_database = (version, now, min((row["expires"] for row in devices), default=None), result)
            return result

    def sync(self, since=None):
        with self.sync_lock:
            return self._sync(since)

    def _sync(self, since):
        database, devices, media_busy, torrent_busy = self._sync_database_view()
        lan = self.lan_state(devices)
        with self.settings.lock:
            settings = {key: self.settings.get(key) for key in (*DEFAULTS, "destination")}
        torrent_tools = self.torrent_tools.status(busy=torrent_busy)
        media = self.media.status(busy=media_busy)
        with self.state_lock:
            view = database | {"instanceId": self.instance_id, "settings": settings, "lan": lan,
                               "product": self.product, "toolsReady": media["ready"], "mediaTools": media,
                               "torrentTools": torrent_tools}
            changed = view != self.last_snapshot
            if changed:
                self.last_snapshot = view
                self.revision += 1
            floor = self.events[0]["revision"] if len(self.events) == EVENT_LIMIT else 0
            reset = type(since) is not int or since < floor or since > self.revision
            return {"instanceId": self.instance_id, "revision": self.revision, "reset": reset,
                    "snapshot": view | {"revision": self.revision} if reset or changed or since != self.revision else None,
                    "events": [] if reset else [event for event in self.events if event["revision"] > since]}

    def execute(self, name, args):
        commands = {
            "probe_file": self.probe_file, "download_file": self.download_file, "urls": self.urls,
            "local": self.local, "convert_local": self.convert_local, "add_outputs": self.add_outputs,
            "reopen_parse": self.reopen_parse,
            "parse_link": self.parse_link, "remove_parse": self.remove_parse, "action": self.action,
            "delete_job": self.delete_job, "clear_finished_jobs": self.clear_finished_jobs,
            "search_job_links": self.search_job_links,
            "asset_link": self.repo.asset_link, "remove_file_history": self.repo.remove_file_history,
            "test_connection": self.test_connection, "check_update": self.check_update, "set_proxy": self.set_proxy,
            "settings_update": self.update_settings, "import_cookies": self.import_cookies,
            "cookies": self.cookies, "export_cookies": self.export_cookies, "clear_cookies": self.clear_cookies,
            "media_tools_status": self.media_status, "media_tools_install": self.media.start,
            "media_tools_cancel": self.media.cancel, "media_tools_uninstall": self.uninstall_media,
            "torrent_tools_status": self.torrent_tools_status, "torrent_tools_install": self.torrent_tools.start,
            "torrent_tools_import": self.torrent_tools.import_wheel, "torrent_tools_cancel": self.torrent_tools.cancel,
            "torrent_tools_uninstall": self.uninstall_torrent_tools,
            "torrent_add_magnet": self.torrents.add_magnet, "torrent_add_file": self.torrents.add_file,
            "torrent_list_files": self.torrents.list_files, "torrent_confirm": self.torrents.confirm,
            "torrent_action": self.torrents.action, "torrent_list_collections": self.torrents.list_collections,
            "torrent_collection_files": self.torrents.collection_files,
            "torrent_refresh_trackers": self.torrents.refresh_trackers,
            "torrent_diagnose_network": self.torrents.diagnose_network,
            "lan_networks": self.networks, "lan_page": self.lan_page,
            "lan_start": self.lan_start, "lan_stop": self.lan.stop,
            "pair_issue": self.pair_issue, "pair_reset": self.pairing.reset, "pair_revoke": self.pairing.revoke,
            "auto_settings": self.get_auto_settings, "auto_settings_update": self.update_auto_settings,
            "auto_desktop_state": self.auto_desktop_state,
            "auto_admin_credentials": self.auto_auth.credentials, "auto_admin_rotate": self.auto_auth.rotate_admin,
            "auto_keys": self.auto_auth.list_keys, "auto_key_issue": self.auto_auth.issue,
            "auto_key_change": self.change_auto_key, "auto_http_status": self.auto_http_status,
            "auto_http_configure": self.configure_auto_http, "auto_http_enable": self.enable_auto_http,
        }
        if name not in commands:
            raise ValueError("此命令不受支持")
        return commands[name](*args)

    def update_settings(self, changes):
        editable = {
            "destination", "themeMode", "openMode", "openApps", "closeMode", "downloadThreads",
            "downloadRetries", "autoSortBySuffix", "savedPathId", "savedPaths", "suffixRules",
        } | TORRENT_DEFAULTS.keys()
        if not isinstance(changes, dict) or changes.keys() - editable:
            raise ValueError("设置项无效")
        for key, modes in (("themeMode", THEME_MODES), ("openMode", OPEN_MODES), ("closeMode", CLOSE_MODES)):
            if key in changes and changes[key] not in modes:
                raise ValueError("设置选项无效")
        for key, lo, hi in (("downloadThreads", 1, 16), ("downloadRetries", 0, 10)):
            if key in changes and (type(changes[key]) is not int or not lo <= changes[key] <= hi):
                raise ValueError("下载设置无效")
        changes = changes | torrent_settings(changes)
        with self.torrents.state_lock:
            with self.repo.lock:
                if changes.keys() & {"destination", "savedPathId", "savedPaths", "suffixRules", "autoSortBySuffix"}:
                    with self.settings.lock:
                        self.automation.files.validate_settings(self.settings.data | changes)
                self.settings.update(**changes)
            if changes.keys() & {"torrentUseProxy", "torrentPort", "torrentUploadLimitKbps", "torrentDownloadLimitKbps"}:
                self.torrents.network_changed()

    @staticmethod
    def networks():
        return [{"address": row.address, "prefix": row.prefix} for row in private_networks()]

    def lan_page(self):
        state = self.lan_state()
        return {"state": state, "networks": [] if state["running"] else self.networks()}

    def lan_start(self, address, prefix, port):
        self.lan.start(Network(address, prefix), port)
        try:
            self.settings.update(lanHost=address, lanPort=port)
        except OSError:
            self.lan.stop()
            raise

    def pair_issue(self):
        with self.lan.lock:
            if not self.lan.running():
                raise RuntimeError("手机连接已关闭")
            self.pairing.issue()
            return self.lan_state()

    def export_cookies(self, target):
        text = self.filtered_cookies()
        if not text:
            return False
        # The desktop has already selected and confirmed the destination in its local save dialog.
        Path(target).write_text(text.rstrip("\n") + "\n", encoding="utf-8")
        return True

    def clear_cookies(self):
        with self.repo.lock:
            self.secrets.clear("cookies.dpapi")
            self.automation.advance_credentials()

    def begin_stop(self, idle_only=False):
        with self.scheduler.lock, self.torrents.lifecycle_lock:
            if idle_only and (self.torrent_tools.installing or self.torrents.busy()
                              or any(row["state"] in ACTIVE + READY for row in self.repo.snapshot())):
                raise Conflict("本机工具正在使用")
            self.scheduler.stop_dispatch.set()
            self.scheduler.wake.set()

    def close(self):
        self.stop_asset_scan.set()
        self.begin_stop()
        self.media.close()
        self.torrent_tools.close()
        self.torrents.close()
        if self.auto_http:
            self.auto_http.close()
        self.lan.close()
        self.scheduler.shutdown(timeout=12)
        if self.asset_scan:
            self.asset_scan.join()
        if self.owns_repo:
            self.repo.close()

    def payload(self, row):
        operation = row["operation"]
        opts = row["options"]
        media = self.media.status()
        binary = {"ffmpeg": media["ffmpeg"], "ffprobe": media["ffprobe"], "workDir": str(self.root / "work")}
        payload = {"operation": operation, **binary}
        if operation in ("probe_local", "convert_local") and not media["ready"]:
            raise MediaError("MEDIA_TOOLS_MISSING")
        if operation == "probe_local":
            return payload | {"input": self.repo.reference(row)}
        if operation == "convert_local":
            payload["input"] = self.repo.reference(row)
            return payload | output_options(operation, opts)
        origin = row["origin"]
        payload.update(url=self.repo.reference(row), proxy=self.proxy(), remote=origin != "desktop")
        if origin == "automation":
            payload.update(self.automation.payload(row))
        if origin != "desktop":
            payload["allowFakeIp"] = self.allow_fake_ip
        elif row["kind"] in ("url", "file") and parts(payload["url"]).hostname.lower() in X_HOSTS:
            text = self.filtered_cookies()
            if text:
                payload.update(cookieText=text, cookieSites=["x.com", "twitter.com"])
        if operation in ("download_file", "download_and_convert"):
            payload.update(threads=opts.get("threads", self.settings.get("downloadThreads")),
                           retries=opts.get("retries", self.settings.get("downloadRetries")))
        if operation == "download_file":
            payload["filename"] = opts["title"]
        if operation == "download_and_convert":
            payload["mediaId"] = row["media"]
            payload.update(output_options(operation, opts))
        return payload

    def probe_file(self, text):
        url = text.strip()
        host = parts(url).hostname
        receipt = self.repo.submit([("file", host, url)], {})
        self.scheduler.wake.set()
        return receipt["sourceIds"][0]

    def download_file(self, source, filename, threads, override_path=None):
        with self.repo.lock:
            folder = self.settings.resolve_file_destination(filename, override_path)
            self.automation.files.check_destination(folder)
            self.check_manual_source(source)
            self.repo.enqueue(source, "", "download_file",
                              {"title": filename, "destination": str(folder), "threads": threads,
                               "retries": self.settings.get("downloadRetries")})
        self.scheduler.wake.set()

    def urls(self, text):
        inputs = []
        for url, index in links(text):
            host = parts(url).hostname
            label = "推特链接" if host in X_HOSTS else host
            inputs.append(("url", label, url + (f"/video/{index}" if index else "")))
        self.submit(inputs)

    def local(self, paths):
        self.require_media()
        unique = {}
        for path in paths:
            absolute = os.path.abspath(path)
            unique.setdefault(os.path.normcase(absolute), absolute)
        inputs = [("local", Path(path).name, path) for path in unique.values()]
        return self.submit(inputs)

    def submit(self, inputs):
        if not inputs:
            raise ValueError
        sources = []
        for offset in range(0, len(inputs), 100):
            sources.extend(self.repo.submit(inputs[offset:offset + 100], {})["sourceIds"])
        self.scheduler.wake.set()
        return sources

    def convert_local(self, selections, destination=None):
        self.require_media()
        if destination is None:
            destination = self.settings.get("destination")
        if not Path(destination).is_absolute():
            raise ValueError("请选择有效的输出文件夹")
        jobs = []
        rule = RULES["start"]["properties"]["payload"]
        with self.repo.lock:
            self.automation.files.check_destination(destination)
            for source, preset, advanced in selections:
                self.check_manual_source(source)
                row = self.repo.one("""SELECT s.label, j.details FROM sources s
                    JOIN jobs j ON j.source=s.id WHERE s.id=? AND j.operation='probe_local'
                    AND j.state='completed'""", (source,))
                info = json.loads(row["details"]).get("localProbe") if row else None
                if not info or info.get("reason"):
                    raise ValueError("请等待媒体探测完成")
                if (preset in ("audio_mp3", "audio_m4a") and not info["audio"] or
                        preset in ("mp4_hd", "mp4_chat", "gif_clip") and not info["video"]):
                    raise MediaError("PARAMETER")
                opts = {"title": Path(row["label"]).stem, "destination": destination,
                        "presetId": preset, "advanced": advanced}
                validate({"operation": "convert_local", "input": "local", "workDir": "work",
                          **output_options("convert_local", opts)}, rule)
                if "endMs" in advanced and advanced["endMs"] <= advanced.get("startMs", 0):
                    raise ValueError("结束时间须晚于开始时间")
                jobs.append((source, "local", "convert_local", opts))
            self.repo.enqueue_many(jobs)
        self.scheduler.wake.set()

    def add_outputs(self, selections, preset, advanced):
        rule = RULES["start"]["properties"]["payload"]
        jobs = []
        for source, kind, item, video, audio, cover in selections:
            if kind == "local" or source_copy_needs_tools(
                    preset, advanced, video, audio, (*item.get("qualities", ()), *item.get("audioTracks", ()))):
                self.require_media()
            opts = {"title": item["title"], "destination": self.settings.get("destination"),
                    "presetId": preset, "advanced": advanced, "cover": "save" if cover else "preview",
                    "coverPath": item.get("localCover")}
            if kind == "local":
                op = "convert_local"
                if audio is not None:
                    opts["audioIndex"] = audio
            else:
                op = "download_and_convert"
                opts.update(videoId=video, audioId=audio)
            source_fields = ({"input": "local"} if kind == "local" else
                             {"url": "https://example.invalid/", "mediaId": item["id"]})
            validate({"operation": op, "workDir": "work", **source_fields, **output_options(op, opts)}, rule)
            jobs.append((source, item["id"], op, opts))
        if "endMs" in advanced and advanced["endMs"] <= advanced.get("startMs", 0):
            raise ValueError
        with self.repo.lock:
            for source, _, _, opts in jobs:
                self.check_manual_source(source)
                self.automation.files.check_destination(opts["destination"])
            self.repo.enqueue_many(jobs)
        self.scheduler.wake.set()

    def reopen_parse(self, source):
        row = self.repo.parsed_source(source)
        return [source, "url", row["label"], row["items"]] if row else None

    def parse_link(self, source):
        row = self.repo.parsed_source(source)
        return self.repo.reference(row) if row else ""

    def remove_parse(self, source=None):
        self.repo.remove_parse(source)

    def action(self, job, action):
        with self.repo.lock:
            row = self.repo.job(job)
            if row and row["origin"] == "automation":
                raise Conflict("自动化订单使用独立取消入口")
            self.repo.action(job, action)
        self.scheduler.wake.set()

    def delete_job(self, job_id):
        self.scheduler.delete_job(job_id)

    def clear_finished_jobs(self, group=None):
        self.scheduler.clear_finished_jobs(group)

    def search_job_links(self, term):
        if not isinstance(term, str) or not 0 < len(term) <= 8192:
            raise ValueError("搜索文字无效")
        term = term.casefold()
        matches, jobs = {}, []
        for row in self.repo.rows("""SELECT j.id, j.source, s.reference
                FROM jobs j JOIN sources s ON s.id=j.source
                LEFT JOIN auto_runs a ON a.batch_id=s.batch
                WHERE a.id IS NULL AND s.kind IN ('file','url','local')"""):
            source = row["source"]
            if source not in matches:
                try:
                    matches[source] = term in self.repo.reference(row).casefold()
                except (OSError, ValueError):
                    matches[source] = False
            if matches[source]:
                jobs.append(row["id"])
        return jobs

    def test_connection(self):
        self.submit([("connection", "推特连接测试", "https://x.com/")])

    def set_proxy(self, mode, value, username=None, password=None):
        if mode not in ("manual", "system", "direct") or not isinstance(value, str) or len(value) > 2048:
            raise ValueError("代理设置无效。")
        if any(item is not None and (not isinstance(item, str) or len(item) > 512) for item in (username, password)):
            raise ValueError("代理设置无效。")
        with self.torrents.state_lock:
            with self.settings.lock:
                old_display = display = self.settings.get("proxyAddress")
                if mode == "manual" and (value != old_display or not value or username or password):
                    normalized = proxy_url(value, username=username or None, password=password or None)
                    parsed = urlsplit(normalized)
                    host = parsed.hostname
                    if ":" in host:
                        host = "[" + host + "]"
                    display = f"{parsed.scheme}://{host}:{parsed.port}"
                    if parsed.username is not None or display != old_display:
                        self.secrets.write("proxy.dpapi", normalized if parsed.username is not None else "")
                self.settings.update(proxyMode=mode, proxyAddress=display)
            self.torrents.network_changed()

    def auto_proxy_test(self):
        with self.settings.lock:
            mode = self.settings.get("proxyMode")
            address = (self.secrets.read("proxy.dpapi") or self.settings.get("proxyAddress")) if mode == "manual" else None
        result = Transport(mode, address, remote=True, allow_fake_ip=self.allow_fake_ip).test_connection()
        return {key: result[key] for key in ("successes", "medianMs", "statuses", "handshake", "message")}

    def import_cookies(self, text):
        jar = parse_cookies(text, ["x.com", "twitter.com"])
        summary = self.cookie_summary(jar)
        if not summary:
            raise ValueError
        with self.repo.lock:
            self.secrets.write("cookies.dpapi", cookie_text(jar))
            self.automation.advance_credentials()
        return summary

    def filtered_cookies(self):
        text = self.secrets.read("cookies.dpapi")
        if not text:
            return None
        jar = parse_cookies(text, ["x.com", "twitter.com"])
        return cookie_text(jar) if len(jar) else None

    @staticmethod
    def cookie_summary(jar):
        counts = {}
        for entry in jar:
            host = entry.domain.lstrip(".")
            counts[host] = counts.get(host, 0) + 1
        return counts

    def cookies(self):
        text = self.secrets.read("cookies.dpapi")
        return self.cookie_summary(parse_cookies(text, ["x.com", "twitter.com"])) if text else {}

    def auto_cookie_status(self):
        with self.repo.lock:
            domains = self.cookies()
            path = self.root / "secrets" / "cookies.dpapi"
            stamp = path.stat().st_mtime if domains and path.is_file() else None
            return {"domains": domains, "count": sum(domains.values()), "updatedAt": instant(stamp)}

    def check_manual_source(self, source):
        if self.repo.one("""SELECT 1 FROM sources s JOIN auto_runs a ON a.batch_id=s.batch
                            WHERE s.id=?""", (source,)):
            raise MediaError("DESTINATION")

    def _submit_auto(self, action, body, key_id, idempotency_key):
        if self.scheduler.stop_dispatch.is_set():
            raise MediaError("INTAKE_PAUSED")
        order, wait = self.automation.submit(action, body, key_id, idempotency_key,
                                             require_media=self.require_media)
        self.scheduler.wake.set()
        return self.automation.get(order, key_id, wait)

    def inspect(self, body, *, key_id=CONSOLE, idempotency_key=None):
        return self._submit_auto("inspect", body, key_id, idempotency_key)

    def deliver(self, body, *, key_id=CONSOLE, idempotency_key=None):
        return self._submit_auto("deliver", body, key_id, idempotency_key)

    def get_auto_job(self, job_id, *, key_id=CONSOLE):
        return self.automation.get(job_id, key_id)

    def cancel_auto_job(self, job_id, *, key_id=CONSOLE):
        self.automation.cancel(job_id, key_id)
        self.scheduler.wake.set()
        return self.get_auto_job(job_id, key_id=key_id)

    def list_auto_assets(self, *, verify_digest=True):
        return self.automation.list_assets(verify_digest=verify_digest)

    def delete_auto_asset(self, asset_id):
        return self.automation.files.remove(asset_id)

    def clear_auto_assets(self):
        return self.automation.files.remove()

    def open_auto_asset(self, asset_id, *, job_id=None, key_id=CONSOLE):
        if job_id is None:
            return self.automation.files.open_asset(asset_id)
        return self.automation.open_for_job(job_id, key_id, asset_id)

    def get_auto_settings(self):
        return self.settings.automation()

    def update_auto_settings(self, changes, settings_revision):
        with self.repo.lock:
            old = self.settings.automation()
            updated = self.settings.update_automation(changes, settings_revision)
            if updated["ttlMinutes"] < old["ttlMinutes"]:
                self.automation.files.tighten_ttl(updated["ttlMinutes"])
            if any(updated[key] < old[key] for key in ("ttlMinutes", "tempQuotaMb")):
                self.automation.files.sweep(force=True)
        self.scheduler.wake.set()
        return updated

    def set_auto_intake(self, accepting):
        with self.repo.lock:
            return self.update_auto_settings({"accepting": accepting}, self.get_auto_settings()["settingsRevision"])

    def change_auto_key(self, key_id, rotate):
        if type(rotate) is not bool:
            raise ValueError
        with self.automation.changed:
            result = self.auto_auth.change_key(key_id, rotate)
            self.automation.changed.notify_all()
        self.scheduler.wake.set()
        return result

    def auto_http_status(self):
        if self.auto_http:
            return self.auto_http.state()
        return {"running": False, "mode": "loopback", "address": None, "port": None,
                "tls": False, "baseUrl": None}

    def auto_desktop_state(self):
        return {"guardrails": self.get_auto_settings(), "listener": self.auto_http_status(),
                "credentials": self.auto_auth.credentials(), "keys": self.auto_auth.list_keys()}

    def configure_auto_http(self, changes):
        if self.auto_http is None:
            raise OSError("自动化监听未装配。")
        return self.auto_http.configure(changes)

    def enable_auto_http(self):
        if self.auto_http is None:
            raise OSError("自动化监听未装配。")
        return self.auto_http.start(force=True)

    def auto_overview(self):
        with self.repo.lock:
            guard = self.get_auto_settings()
            runs = {row["state"]: row["n"] for row in self.repo.rows(
                "SELECT state,count(*) AS n FROM auto_runs GROUP BY state")}
            today = datetime.fromtimestamp(self.clock()).date().isoformat()
            metrics = {row["metric"]: row["count"] for row in self.repo.rows(
                "SELECT metric,count FROM auto_counts WHERE local_day=?", (today,))}
            return {"appVersion": self.product["version"], "version": self.product["version"],
                    "mediaTools": self.media_status(),
                    "running": not self.scheduler.stop_dispatch.is_set(),
                    "accepting": guard["accepting"], "settingsRevision": guard["settingsRevision"],
                    "queued": runs.get("queued", 0) + runs.get("recovering", 0),
                    "runningCount": runs.get("running", 0) + runs.get("stopping", 0),
                    "tempBytes": self.automation.files.usage(), "tempLimitBytes": guard["tempQuotaMb"] * MB,
                    "today": {key: metrics.get(key, 0) for key in ("accepted", "completed", "reused", "rejected")}}

    @staticmethod
    def _admin_queue_item(view, kind, row=None):
        stage = view["stage"] if view["stage"] in ADMIN_STAGES else "running"
        details = row["details"] if row else {}
        code = (view["error"] or {}).get("code")
        summary = ERRORS[code]["message"] if code in ERRORS else ""
        progress = {key: details[key] for key in ("receivedBytes", "totalBytes", "bytesPerSecond")
                    if type(details.get(key)) is int and details[key] >= 0}
        preview = view.get("preview") or {}
        return {key: view[key] for key in ("jobId", "action", "state", "percent", "updatedAt", "reused")} | {
            "kind": kind, "stage": stage, "progress": progress,
            "title": redact_diagnostic(preview.get("title") or "")[:180],
            "diagnostic": {"stage": stage, "summary": redact_diagnostic(summary), "traceId": view["jobId"],
                           "details": [f"错误代码 {code}"] if code in ERRORS else []}}

    def auto_trial(self, action, body):
        view = (self.inspect if action == "inspect" else self.deliver)(body)
        return self._admin_queue_item(view, CONSOLE)

    def auto_queue(self):
        with self.repo.lock:
            orders = self.repo.rows("""SELECT q.*,k.kind FROM auto_requests q JOIN auto_keys k ON k.id=q.key_id
                LEFT JOIN auto_queue_hidden h ON h.id=q.id WHERE h.id IS NULL ORDER BY q.rowid DESC""")
            rows = self.repo.snapshot()
            hidden = {row["id"] for row in self.repo.rows("SELECT id FROM auto_queue_hidden")}
            current = {}
            for row in rows:
                current.setdefault(row["batch"], row)
            runs = {row["id"]: row["batch_id"] for row in self.repo.rows("SELECT id,batch_id FROM auto_runs")}
            view = [self._admin_queue_item(self.automation._view(order, verify_digest=False), order["kind"],
                                          current.get(runs[order["run_id"]])) for order in orders]
            for row in rows:
                if row["origin"] == "automation" or row["id"] in hidden:
                    continue
                details = row["details"]
                display = {"jobId": row["id"], "action": row["operation"], "state": row["state"],
                           "stage": row["stage"], "updatedAt": row["updated"], "percent": details.get("percent"),
                           "reused": False, "error": {"code": details.get("errorCode")}}
                view.append(self._admin_queue_item(display, row["origin"], row))
        return sorted(view, key=lambda row: row["updatedAt"], reverse=True)

    def admin_queue_action(self, job_id, remove=False):
        with self.repo.lock:
            if self.repo.one("SELECT 1 FROM auto_queue_hidden WHERE id=?", (job_id,)):
                raise KeyError(job_id)
            order = self.repo.one("SELECT * FROM auto_requests WHERE id=?", (job_id,))
            if order:
                if remove:
                    if order["state"] not in JOB_TERMINAL:
                        raise Conflict("请先取消任务或等待执行完成。")
                    with self.repo.write() as db:
                        db.execute("INSERT INTO auto_queue_hidden VALUES (?)", (job_id,))
                else:
                    self.automation.cancel(job_id, order["key_id"], admin=True)
                    self.scheduler.wake.set()
                return
            row = self.repo.job(job_id)
            if not row or row["origin"] == "automation":
                raise KeyError(job_id)
            if remove:
                if row["state"] not in JOB_TERMINAL:
                    raise Conflict("请先取消任务或等待执行完成。")
                with self.repo.write() as db:
                    db.execute("INSERT INTO auto_queue_hidden VALUES (?)", (job_id,))
            else:
                self.action(job_id, "cancel")

