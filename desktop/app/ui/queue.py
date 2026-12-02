from PySide6.QtCore import QEasingCurve, QPropertyAnimation, QTimer, Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QProgressBar, QScrollArea, QTabWidget, QVBoxLayout, QWidget
from shared.engine.contracts import ERRORS

from ..repository import ACTIVE, FINISHED, PARSE_OPERATIONS
from .common import (EmptyState, add_search_icon, badge, button, card, confirm, duration, label, message,
                     page, show_diagnostic, size, speed, style_property)

STATES = {"queued": "排队中", "probing": "正在解析", "downloading": "正在下载", "converting": "正在转格式",
          "waiting_convert": "等待转格式", "publishing": "正在保存", "completed": "已完成", "paused": "已暂停",
          "pausing": "正在暂停", "cancelling": "正在取消", "cancelled": "已取消", "retry_wait": "等待重试",
          "failed": "失败"}
ACTIONS = {"pause": "暂停", "resume": "继续", "retry": "重试", "cancel": "取消"}
ACTION_ICONS = {"pause": "pause", "resume": "play", "retry": "retry", "cancel": "stop"}
STATE_TONES = {"completed": "success", "failed": "danger", "cancelled": "neutral",
               "paused": "warning", "pausing": "warning", "retry_wait": "warning", "cancelling": "warning"}
GROUPS = (("outputs", "下载与转换"), ("parses", "解析记录"))
EMPTY_HINTS = {"outputs": "从首页添加下载，或在格式转换页添加本地文件。",
               "parses": "在首页解析网页链接后，解析任务会显示在这里。"}


class JobCard(QWidget):
    def __init__(self, action, reopen, delete, open_asset):
        super().__init__()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        pane, content = card()
        outer.addWidget(pane)
        row = QHBoxLayout()
        self.title, self.state = label("", "sectionTitle", True), badge("")
        row.addWidget(self.title, 1)
        row.addWidget(self.state)
        content.addLayout(row)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setAccessibleName("任务进度")
        self.bar.setRange(0, 100)
        self.motion = QPropertyAnimation(self.bar, b"value", self)
        self.motion.setDuration(190)
        self.motion.setEasingCurve(QEasingCurve.Type.OutCubic)
        content.addWidget(self.bar)
        self.stats = label("", "measurement", True)
        self.problem = label("", "error", True)
        content.addWidget(self.stats)
        content.addWidget(self.problem)
        row = QHBoxLayout()
        self.debug = None
        self.diagnostic_button = button("查看排查详情", lambda: show_diagnostic(self, self.debug))
        row.addWidget(self.diagnostic_button)
        self.reopen_button = button("查看并下载", reopen, "soft", icon="download")
        row.addWidget(self.reopen_button)
        self.asset_button = button("去成品库查看", open_asset, "soft", icon="folder-open")
        row.addWidget(self.asset_button)
        row.addStretch()
        self.buttons = {}
        for key, title in ACTIONS.items():
            self.buttons[key] = button(title, lambda _, k=key: action(k), icon=ACTION_ICONS[key])
            row.addWidget(self.buttons[key])
        row.addWidget(button("删除", delete, icon="trash"))
        content.addLayout(row)

    def update_job(self, row, live, can_reopen=False, can_open_asset=False):
        state = row["state"]
        data = row["details"] | live
        self.title.setText((row.get("previewTitle") or row.get("filename") or row["options"].get("title")
                            or row["label"])[:240])
        caption = STATES.get(state, "等待处理")
        if state == "paused" and data.get("pauseReason"):
            caption += "・" + data["pauseReason"]
        if state == "completed" and row["operation"] in PARSE_OPERATIONS:
            caption = "解析完成"
        self.state.setText(caption)
        style_property(self.state, "tone", STATE_TONES.get(state, "info"))
        self.reopen_button.setVisible(state == "completed" and row["operation"] == "probe_url" and can_reopen)
        self.asset_button.setVisible(state == "completed" and can_open_asset)
        target = data.get("percent")
        if target is None and state in ("probing", "downloading", "converting", "publishing"):
            self.motion.stop()
            self.bar.setRange(0, 0)
        else:
            self.bar.setRange(0, 100)
            target = target if target is not None else (100 if state == "completed" else 0)
            if self.motion.endValue() != target or self.bar.value() < 0:
                self.motion.stop()
                self.motion.setStartValue(max(0, self.bar.value()))
                self.motion.setEndValue(target)
                self.motion.start()
        notes = []
        if target is not None:
            notes.append(f"{target}%")
        if "receivedBytes" in data:
            notes.append("已收 " + size(data["receivedBytes"]) +
                         (" / " + size(data["totalBytes"]) if data.get("totalBytes") else ""))
        if state == "downloading" and data.get("threads") is not None:
            notes.append(f'{data["threads"]} 个活跃线程')
        if data.get("bytesPerSecond"):
            notes.append(speed(data["bytesPerSecond"]))
        if data.get("etaSeconds") is not None:
            notes.append("剩余 " + duration(data["etaSeconds"] * 1000))
        if data.get("strategy"):
            notes.append(data["strategy"])
        self.stats.setText("  ·  ".join(notes))
        problem = ERRORS.get(data.get("errorCode"))
        self.problem.setText((data.get("errorMessage") or problem["message"]) + " " + problem["action"]
                             if problem else data.get("coverWarning", ""))
        self.problem.setVisible(bool(self.problem.text()))
        self.debug = data.get("debug")
        self.diagnostic_button.setVisible(state == "failed" and bool(self.debug))
        visible = {
            "pause": state in ("queued", "retry_wait", "probing", "downloading", "converting", "waiting_convert"),
            "resume": state == "paused",
            "retry": state in ("retry_wait", "failed", "cancelled"),
            "cancel": state in ("queued", "retry_wait", "probing", "downloading", "converting", "waiting_convert",
                                "pausing", "paused", "failed"),
        }
        for key, item in self.buttons.items():
            item.setVisible(visible[key])


class QueueView(QWidget):
    search_finished = Signal(int, object)

    def __init__(self, controller, reopen, open_asset):
        super().__init__()
        self.ctrl = controller
        self.reopen = reopen
        self.open_asset = open_asset
        self.history_sources = set()
        self.cards, self.live = {}, {}
        self.assets_by_job = {}
        self.search_generation = 0
        self.link_matches = set()
        pane, layout = page("任务队列", "查看和管理任务进度。删除任务会保留已保存的文件。")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(pane)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索任务标题、文件名或链接…")
        self.search.setAccessibleName(self.search.placeholderText())
        self.search.setClearButtonEnabled(True)
        add_search_icon(self.search)
        self.tabs = QTabWidget()
        self.tabs.setAccessibleName("任务分类")
        self.tabs.tabBar().setObjectName("queueSegments")
        self.tabs.tabBar().setExpanding(False)
        toolbar = QWidget()
        search_row = QHBoxLayout(toolbar)
        search_row.setContentsMargins(8, 0, 1, 4)
        self.search.setMinimumWidth(232)
        search_row.addWidget(self.search)
        self.tabs.setCornerWidget(toolbar)
        self.lists, self.empty, self.clear_buttons = {}, {}, {}
        for group, title in GROUPS:
            tab = QWidget()
            panel = QVBoxLayout(tab)
            panel.setContentsMargins(0, 8, 0, 0)
            tools = QHBoxLayout()
            tools.addStretch()
            clear = button("清理已结束任务", lambda _, g=group: self.clear_finished(g), icon="trash")
            tools.addWidget(clear)
            panel.addLayout(tools)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            content = QWidget()
            tasks = QVBoxLayout(content)
            tasks.setContentsMargins(0, 0, 4, 0)
            tasks.setSpacing(12)
            empty = EmptyState("queue", "", EMPTY_HINTS[group])
            tasks.addWidget(empty)
            tasks.addStretch()
            scroll.setWidget(content)
            panel.addWidget(scroll)
            self.tabs.addTab(tab, title)
            self.lists[group], self.empty[group], self.clear_buttons[group] = tasks, empty, clear
        layout.addWidget(self.tabs, 1)
        self.search_timer = QTimer(self, interval=120, singleShot=True)
        self.search_timer.timeout.connect(self.search_links)
        self.search.textChanged.connect(self.filter_changed)
        self.search_finished.connect(self.apply_link_matches, Qt.ConnectionType.QueuedConnection)
        controller.changed.connect(self.refresh)
        controller.progress.connect(self.progress)
        self.refresh()

    def progress(self, job, data):
        if job in self.cards:
            widget, row = self.cards[job]
            if row["attempt"] != data["attempt"] or row["state"] not in ACTIVE:
                return
            self.live[job] = data
            widget.update_job(row, data, row["source"] in self.history_sources, job in self.assets_by_job)

    @staticmethod
    def group(row):
        return "parses" if row["operation"] in PARSE_OPERATIONS else "outputs"

    def filter_changed(self):
        self.search_generation += 1
        self.link_matches.clear()
        self.search_timer.stop()
        if self.search.text().strip():
            self.search_timer.start()
        self.filter_cards()

    def search_links(self):
        generation = self.search_generation
        future = self.ctrl.command_future("search_job_links", self.search.text().strip(), prepare=set)
        future.add_done_callback(lambda result: self.search_finished.emit(generation, result))

    def apply_link_matches(self, generation, future):
        if generation != self.search_generation:
            return
        try:
            self.link_matches = future.result()
        except (OSError, ValueError):
            return
        self.filter_cards()

    def filter_cards(self):
        term = self.search.text().strip().casefold()
        counts = dict.fromkeys(self.lists, 0)
        for job, (widget, row) in self.cards.items():
            fields = [row["label"], row["options"].get("title", ""), row.get("filename", ""), row.get("previewTitle", "")]
            fields.extend(asset["name"] for asset in self.assets_by_job.get(job, ()))
            visible = job in self.link_matches or any(term in (value or "").casefold() for value in fields)
            widget.setVisible(visible)
            counts[self.group(row)] += visible
        for group, empty in self.empty.items():
            empty.setText("没有匹配的任务。" if term else "这里还没有任务。")
            empty.description.setText("可换一个关键词，或清空搜索查看全部任务。" if term else EMPTY_HINTS[group])
            empty.setVisible(not counts[group])

    def refresh(self):
        rows = self.ctrl.jobs()
        remaining = {row["id"] for row in rows}
        new_jobs = remaining - self.cards.keys()
        for job in self.cards.keys() - remaining:
            widget, row = self.cards.pop(job)
            self.live.pop(job, None)
            self.lists[self.group(row)].removeWidget(widget)
            widget.hide()
            widget.deleteLater()
        history = {row["source"]: row["title"] for row in self.ctrl.history()}
        self.history_sources = set(history)
        self.assets_by_job = {}
        for category in ("media", "file"):
            for asset in self.ctrl.assets(category):
                self.assets_by_job.setdefault(asset["job"], []).append(asset)
        for index, (group, title) in enumerate(GROUPS):
            group_rows = [row for row in rows if self.group(row) == group]
            self.tabs.setTabText(index, f"{title}（{len(group_rows)}）")
            self.clear_buttons[group].setEnabled(any(row["state"] in FINISHED for row in group_rows))
        for row in reversed(rows):
            if row["operation"] == "probe_url" and row["source"] in history:
                row = row | {"previewTitle": history[row["source"]]}
            job = row["id"]
            if job not in self.cards:
                widget = JobCard(lambda action, j=job: self.action(j, action),
                                 lambda _, source=row["source"]: self.reopen(source),
                                 lambda _, j=job: self.delete(j),
                                 lambda _, j=job: self.open_job_asset(j))
                self.lists[self.group(row)].insertWidget(1, widget)
            else:
                widget, before = self.cards[job]
                if before["attempt"] != row["attempt"] or row["state"] not in ACTIVE:
                    self.live.pop(job, None)
            self.cards[job] = widget, row
            widget.update_job(row, self.live.get(job, {}), row["source"] in self.history_sources,
                              job in self.assets_by_job)
        if new_jobs and self.search.text().strip():
            self.filter_changed()
        else:
            self.filter_cards()

    def open_job_asset(self, job):
        assets = self.assets_by_job.get(job)
        if assets:
            asset = min(assets, key=lambda item: (item["status"] != "published", item["kind"] == "cover"))
            self.open_asset(asset["category"], asset["id"])

    def action(self, job, action):
        try:
            self.ctrl.action(job, action)
        except Exception:
            message(self, "操作未完成", "任务状态刚刚改变，请刷新后再试。")

    def delete(self, job):
        row = self.ctrl.job(job)
        if row is None:
            return
        if row["state"] in ACTIVE + ("running",) and not confirm(
                self, "停止并删除任务", "该任务正在进行中，确定停止并从队列移除吗？已保存的文件不会被删除。",
                "停止并删除"):
            return
        try:
            self.ctrl.delete_job(job)
        except Exception:
            message(self, "任务未移除", "请检查本机任务库是否可写。")

    def clear_finished(self, group):
        if confirm(self, "清理已结束任务",
                   "将移除此页签中已完成、已取消和失败的任务记录。已保存的成品和暂停的任务会保留。", "清理"):
            try:
                self.ctrl.clear_finished_jobs(group)
            except Exception:
                message(self, "任务未清理", "请检查本机任务库是否可写。")
