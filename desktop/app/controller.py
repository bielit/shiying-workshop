import ipaddress
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from PySide6.QtCore import QObject, Signal
from shared.engine.ipc import RULES, validate
from shared.engine.policy import links, parts, X_HOSTS, parse_cookies
from shared.engine.transport import proxy_url

from .config import DATA, FFPROBE, FFMPEG
from .lan.pairing import Pairing
from .lan.server import LanServer
from .platform_win.secrets import Secrets, transform
from .repository import Repository
from .scheduler import Scheduler


def output_options(operation, options):
    tracks = ("audioIndex",) if operation == "convert_local" else ("videoId", "audioId")
    return {key: options[key] for key in ("presetId", "advanced", *tracks) if key in options}


class Controller(QObject):
    changed = Signal()
    progress = Signal(str, dict)
    preview = Signal(str, str, str, list)
    preview_error = Signal(str, dict)
    file_preview = Signal(str, dict)
    file_error = Signal(str, str)
    connection = Signal(dict)
    lan_changed = Signal()

    def __init__(self, settings):
        super().__init__()
        self.settings = settings
        self.secrets = Secrets()
        self.repo = Repository(DATA / "queue.sqlite3", lambda text: transform(text.encode("utf-8")),
                               lambda value: transform(value, decrypt=True).decode("utf-8"))
        self.repo.recover()
        self.pairing = Pairing(self.repo, transform, lambda value: transform(value, decrypt=True))
        self.lan = LanServer(self.repo, self.pairing, lambda: self.settings.get("destination"), self.lan_changed.emit)
        self.scheduler = Scheduler(self.repo, self.payload, self.notify)

    def notify(self, kind, value):
        if kind == "changed":
            self.changed.emit()
        elif kind == "connection":
            self.connection.emit(value)
        else:
            getattr(self, kind).emit(*value)

    def payload(self, row):
        operation = row["operation"]
        opts = row["options"]
        binary = {"ffmpeg": str(FFMPEG), "ffprobe": str(FFPROBE), "workDir": str(DATA / "work")}
        payload = {"operation": operation, **binary}
        if operation == "probe_local":
            return payload | {"input": self.repo.reference(row)}
        if operation == "convert_local":
            payload["input"] = self.repo.reference(row)
            return payload | output_options(operation, opts)
        mode = self.settings.get("proxyMode")
        proxy = {"mode": mode}
        if mode == "manual":
            proxy["url"] = self.secrets.read("proxy.dpapi") or self.settings.get("proxyAddress")
        payload.update(url=self.repo.reference(row), proxy=proxy, remote=bool(row["device"]))
        if row["kind"] in ("url", "file") and not row["device"] and parts(payload["url"]).hostname in X_HOSTS:
            cookie_text = self.secrets.read("cookies.dpapi")
            if cookie_text:
                payload.update(cookieText=cookie_text, cookieSites=["x.com", "twitter.com"])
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
        self.changed.emit()
        return receipt["sourceIds"][0]

    def download_file(self, source, filename, threads, override_path=None):
        folder = self.settings.resolve_file_destination(filename, override_path)
        self.repo.enqueue(source, "", "download_file",
                          {"title": filename, "destination": str(folder), "threads": threads,
                           "retries": self.settings.get("downloadRetries")})
        self.scheduler.wake.set()
        self.changed.emit()

    def urls(self, text):
        inputs = []
        for url, index in links(text):
            host = parts(url).hostname
            label = "推特链接" if host in X_HOSTS else host
            inputs.append(("url", label, url + (f"/video/{index}" if index else "")))
        self.submit(inputs)

    def local(self, paths):
        unique = dict.fromkeys(str(Path(path).resolve()) for path in paths)
        self.submit([("local", Path(path).name, path) for path in unique if Path(path).is_file()])

    def submit(self, inputs):
        if not inputs:
            raise ValueError
        for offset in range(0, len(inputs), 100):
            self.repo.submit(inputs[offset:offset + 100], {})
        self.scheduler.wake.set()
        self.changed.emit()

    def add_outputs(self, selections, preset, advanced):
        rule = RULES["start"]["properties"]["payload"]
        jobs = []
        for source, kind, item, video, audio, cover in selections:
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
        self.repo.enqueue_many(jobs)
        self.scheduler.wake.set()
        self.changed.emit()

    def reopen_parse(self, source):
        record = self.repo.parsed_source(source)
        if not record:
            return False
        self.preview.emit(source, "url", record["label"], record["items"])
        return True

    def remove_parse(self, source=None):
        self.repo.remove_parse(source)
        self.changed.emit()

    def action(self, job, action):
        self.repo.action(job, action)
        self.scheduler.wake.set()
        self.changed.emit()

    def delete_job(self, job_id):
        self.scheduler.delete_job(job_id)

    def clear_finished_jobs(self):
        self.scheduler.clear_finished_jobs()

    def test_connection(self):
        self.submit([("connection", "推特连接测试", "https://x.com/")])

    def set_proxy(self, mode, value):
        old_display = self.settings.get("proxyAddress")
        if mode == "manual" and (value != old_display or not value):
            normalized = proxy_url(value)
            parsed = urlsplit(normalized)
            host = parsed.hostname
            if ":" in host:
                host = "[" + host + "]"
            display = f"{parsed.scheme}://{host}:{parsed.port}"
            self.secrets.write("proxy.dpapi", normalized if parsed.username is not None else "")
        else:
            display = old_display
        self.settings.update(proxyMode=mode, proxyAddress=display)
        self.changed.emit()

    def import_cookies(self, file):
        with Path(file).open("rb") as stream:
            data = stream.read(5 * 1024 * 1024 + 1)
        if len(data) > 5 * 1024 * 1024:
            raise ValueError
        text = data.decode("utf-8-sig")
        jar = parse_cookies(text, ["x.com", "twitter.com"])
        summary = self.cookie_summary(jar)
        if not summary:
            raise ValueError
        self.secrets.write("cookies.dpapi", text)
        return summary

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

    def close(self):
        self.lan.close()
        self.scheduler.shutdown()
        self.repo.close()
