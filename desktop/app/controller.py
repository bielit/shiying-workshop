"""Qt signals and local views over the independent engine client."""
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import RLock

from PySide6.QtCore import QEventLoop, QObject, Qt, QTimer, Signal

from .config import SettingValues
from .engine_client import EngineUnavailable, EngineVersionError


class Preferences(SettingValues):
    def __init__(self, controller):
        self.controller = controller
        self.lock = RLock()
        self.data = {}

    def update(self, **changes):
        self.controller.command("settings_update", changes)


class Controller(QObject):
    changed = Signal()
    progress = Signal(str, dict)
    preview = Signal(str, str, str, list)
    preview_error = Signal(str, dict)
    preview_cleared = Signal()
    file_preview = Signal(str, dict)
    connection = Signal(dict)
    lan_changed = Signal()
    availability = Signal(str)
    restore_file = Signal(str, list)
    completed = Signal()
    polled = Signal(object)

    def __init__(self, client, *, auto_start=False):
        super().__init__()
        self.client = client
        self.preferences = Preferences(self)
        self.snapshot = {}
        self.instance_id = None
        self.revision = None
        self.spawned = None
        self.stopping = False
        self.closed = False
        self.waiting = False
        self.polling = False
        self.status = ""
        self.next_attempt = 0
        self.backoff = .5
        self.restart_attempted = False
        self.seen_previews = {}
        self.seen_file = None
        self.home_error = None
        self.io = ThreadPoolExecutor(max_workers=1, thread_name_prefix="engine-client")
        self.timer = QTimer(self, interval=400)
        self.timer.timeout.connect(self.poll)
        self.polled.connect(self.on_poll, Qt.ConnectionType.QueuedConnection)
        try:
            if auto_start:
                _, self.spawned = self.run_io(self.client.attach)
            self.apply_sync(self.run_io(self.client.sync), restore=False)
        except BaseException:
            self.close()
            raise

    def run_io(self, fn, *args, **kwargs):
        loop = QEventLoop(self)
        self.completed.connect(loop.quit, Qt.ConnectionType.QueuedConnection)
        self.waiting = True
        try:
            future = self.io.submit(fn, *args, **kwargs)
            future.add_done_callback(lambda _: self.completed.emit())
            loop.exec(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
            return future.result()
        finally:
            self.waiting = False
            self.completed.disconnect(loop.quit)
            loop.deleteLater()

    def start_polling(self):
        self.timer.start()

    def poll(self):
        if self.closed or self.stopping or self.waiting or self.polling or time.monotonic() < self.next_attempt:
            return
        self.polling = True
        instance, revision = self.instance_id, self.revision
        future = self.io.submit(self.client.sync, instance, revision)
        future.add_done_callback(self.polled.emit)

    def on_poll(self, future):
        self.polling = False
        if self.closed or self.stopping or self.waiting:
            return
        try:
            update = future.result()
        except EngineVersionError as exc:
            self.set_status(str(exc))
            self.next_attempt = time.monotonic() + 5
            return
        except EngineUnavailable:
            self.next_attempt = time.monotonic() + self.backoff
            self.backoff = min(5, self.backoff * 2)
            if not self.client.discovery.path.exists():
                self.set_status("后台引擎已停止，重新打开程序可启动。")
            else:
                self.set_status("后台引擎暂时断开，正在重新连接。")
                if not self.restart_attempted and self.backoff >= 2:
                    self.restart_attempted = True
                    try:
                        self.run_io(self.client.attach)
                    except OSError:
                        pass
            return
        self.backoff = .5
        self.set_status("")
        self.apply_sync(update)

    def set_status(self, status):
        if status != self.status:
            self.status = status
            self.availability.emit(status)

    def apply_sync(self, update, *, restore=True):
        previous = self.snapshot
        same = update["instanceId"] == self.instance_id
        if same and self.revision is not None and update["revision"] < self.revision:
            return
        previous_revision = self.revision if same else None
        self.instance_id, self.revision = update["instanceId"], update["revision"]
        if update["snapshot"] is not None:
            self.snapshot = update["snapshot"]
            self.preferences.data = self.snapshot["settings"]
            if self.snapshot != previous:
                self.changed.emit()
            if self.snapshot["lan"] != previous.get("lan"):
                self.lan_changed.emit()
        if restore and update["reset"]:
            self.restore_home()
        for event in update["events"]:
            if previous_revision is not None and event["revision"] <= previous_revision:
                continue
            kind, value = event["kind"], event["value"]
            if kind == "connection":
                self.connection.emit(value)
            elif kind == "preview":
                self.show_preview(value, force=True)
            elif kind == "file_preview":
                self.seen_file = value
                self.file_preview.emit(*value)
            elif kind == "progress":
                self.progress.emit(*value)
        if restore and not update["reset"]:
            self.refresh_home_error()

    def show_preview(self, preview, *, force=False):
        source = preview[0]
        if force or self.seen_previews.get(source) != preview:
            self.seen_previews[source] = preview
            self.preview.emit(*preview)

    def restore_home(self):
        home = self.snapshot["home"]
        for preview in home["previews"]:
            self.show_preview(preview)
        if home["file"] and home["file"][0] == "file_preview" and home["file"][1] != self.seen_file:
            self.seen_file = home["file"][1]
            self.restore_file.emit(*home["file"])
        self.refresh_home_error()

    def refresh_home_error(self):
        error = self.snapshot["home"]["error"]
        if error == self.home_error:
            return
        previous, self.home_error = self.home_error, error
        if error.get("errorMessage"):
            self.preview_error.emit(error["errorMessage"], error.get("debug") or {})
        elif previous:
            self.preview_cleared.emit()

    def command(self, name, *args):
        reply = self.run_io(self.client.command, name, *args, instance=self.instance_id, revision=self.revision)
        self.apply_sync(reply["sync"])
        return reply["result"]

    def command_future(self, name, *args, prepare=None):
        instance, revision = self.instance_id, self.revision

        def request():
            reply = self.client.command(name, *args, instance=instance, revision=revision)
            return prepare(reply["result"]) if prepare else reply

        return self.io.submit(request)

    def torrent_tools(self):
        return self.snapshot.get("torrentTools", {})

    def torrent_summary(self):
        return self.snapshot.get("torrentSummary", {})

    def torrent_jobs(self):
        return self.snapshot.get("torrentJobs", [])

    def torrent_job(self, task_id):
        return next((row for row in self.torrent_jobs() if row["id"] == task_id), None)

    def torrent_collections(self):
        return self.snapshot.get("torrentCollections", [])

    def torrent_tools_status(self):
        return self.command("torrent_tools_status")

    def torrent_tools_install(self, online=False):
        return self.command("torrent_tools_install", online)

    def torrent_tools_import(self, path):
        return self.command("torrent_tools_import", str(path))

    def torrent_tools_cancel(self):
        return self.command("torrent_tools_cancel")

    def torrent_tools_uninstall(self):
        return self.command("torrent_tools_uninstall")

    def torrent_add_magnet(self, uri, destination=None, reuse_active=False):
        return self.command("torrent_add_magnet", uri, destination, reuse_active)

    def torrent_add_file(self, path, destination=None, reuse_active=False):
        return self.command("torrent_add_file", str(path), destination, reuse_active)

    def torrent_list_files(self, task_id, query="", ext="", offset=0, limit=200):
        return self.command("torrent_list_files", task_id, query, ext, offset, limit)

    def torrent_confirm(self, task_id, indices, destination=None, sequential=False):
        return self.command("torrent_confirm", task_id, indices, destination, sequential)

    def torrent_action(self, task_id, action):
        return self.command("torrent_action", task_id, action)

    def torrent_list_collections(self):
        return self.command("torrent_list_collections")

    def torrent_collection_files(self, collection_id):
        return self.command("torrent_collection_files", collection_id)

    def torrent_refresh_trackers(self, persist=True):
        return self.command("torrent_refresh_trackers", persist)

    def jobs(self):
        return self.snapshot["jobs"]

    def job(self, job_id):
        return next((row for row in self.jobs() if row["id"] == job_id), None)

    def assets(self, category):
        return self.snapshot["assets"][category]

    def history(self):
        return self.snapshot["history"]

    def lan_state(self):
        return self.snapshot["lan"]

    def reopen_parse(self, source):
        preview = self.command("reopen_parse", source)
        if preview:
            self.show_preview(preview, force=True)
        return bool(preview)

    def probe_file(self, text):
        return self.command("probe_file", text)

    def download_file(self, source, filename, threads, override_path=None):
        self.command("download_file", source, filename, threads, override_path)

    def urls(self, text):
        self.command("urls", text)

    def local(self, paths):
        return self.command("local", paths)

    def convert_local(self, selections, destination=None):
        return self.command("convert_local", selections, destination)

    def add_outputs(self, selections, preset, advanced):
        self.command("add_outputs", selections, preset, advanced)

    def remove_parse(self, source=None):
        self.command("remove_parse", source)

    def action(self, job, action):
        self.command("action", job, action)

    def delete_job(self, job_id):
        self.command("delete_job", job_id)

    def clear_finished_jobs(self, group=None):
        self.command("clear_finished_jobs", group)

    def test_connection(self):
        self.command("test_connection")

    def set_proxy(self, mode, value):
        self.command("set_proxy", mode, value)

    @staticmethod
    def read_cookie_file(file):
        with Path(file).open("rb") as stream:
            data = stream.read(5 * 1024 * 1024 + 1)
        if len(data) > 5 * 1024 * 1024:
            raise ValueError
        return data.decode("utf-8-sig")

    def import_cookies(self, file):
        return self.command("import_cookies", self.read_cookie_file(file))

    def cookies(self):
        return self.command("cookies")

    def stop_engine(self, *, idle_only=False):
        self.stopping = True
        try:
            self.run_io(self.client.stop, self.instance_id, idle_only=idle_only)
        except BaseException:
            self.stopping = False
            raise

    def close(self):
        self.closed = True
        self.timer.stop()
        self.io.shutdown(wait=True, cancel_futures=True)
