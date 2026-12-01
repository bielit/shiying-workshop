from PySide6.QtCore import QEasingCurve, QPropertyAnimation, QTimer
from PySide6.QtWidgets import QHBoxLayout, QProgressBar, QScrollArea, QVBoxLayout, QWidget
from shared.engine.contracts import ERRORS

from ..repository import ACTIVE, FINISHED
from .common import button, card, confirm, duration, label, message, page, show_diagnostic, size

STATES = {"queued": "排队中", "probing": "正在解析", "downloading": "正在下载", "converting": "正在转格式",
          "waiting_convert": "等待转格式", "publishing": "正在保存", "completed": "已完成", "paused": "已暂停",
          "pausing": "正在暂停", "cancelling": "正在取消", "cancelled": "已取消", "retry_wait": "等待重试",
          "failed": "失败"}
ACTIONS = {"pause": "暂停", "resume": "继续", "retry": "重试", "cancel": "取消"}


class JobCard(QWidget):
    def __init__(self, action, reopen, delete):
        super().__init__()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        pane, content = card()
        outer.addWidget(pane)
        row = QHBoxLayout()
        self.title, self.state = label("", "sectionTitle", True), label("", "badge")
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
        self.stats = label("", "muted", True)
        self.problem = label("", "error", True)
        content.addWidget(self.stats)
        content.addWidget(self.problem)
        row = QHBoxLayout()
        self.debug = None
        self.diagnostic_button = button("查看排查详情", lambda: show_diagnostic(self, self.debug))
        row.addWidget(self.diagnostic_button)
        self.reopen_button = button("查看并下载", reopen, "soft")
        row.addWidget(self.reopen_button)
        row.addStretch()
        self.buttons = {}
        for key, title in ACTIONS.items():
            self.buttons[key] = button(title, lambda _, k=key: action(k))
            row.addWidget(self.buttons[key])
        row.addWidget(button("删除", delete))
        content.addLayout(row)

    def update_job(self, row, live, can_reopen=False):
        state = row["state"]
        data = row["details"] | live
        self.title.setText(row["options"].get("title", row["label"])[:240])
        caption = STATES.get(state, "等待处理")
        if state == "paused" and data.get("pauseReason"):
            caption += "・" + data["pauseReason"]
        if state == "completed" and row["operation"] in ("probe_url", "probe_local"):
            caption = "解析完成"
        self.state.setText(caption)
        self.reopen_button.setVisible(state == "completed" and row["operation"] == "probe_url" and can_reopen)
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
            notes.append(size(round(data["bytesPerSecond"])) + "每秒")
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
    def __init__(self, controller, reopen):
        super().__init__()
        self.ctrl = controller
        self.reopen = reopen
        self.history_sources = set()
        self.cards, self.live = {}, {}
        pane, layout = page("任务队列", "查看和管理任务进度。删除任务会保留已保存的文件。")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(pane)
        outer.addWidget(scroll)
        self.layout = layout
        tools = QHBoxLayout()
        tools.addStretch()
        self.clear_button = button("清理已结束任务", self.clear_finished)
        tools.addWidget(self.clear_button)
        layout.addLayout(tools)
        self.empty = label("还没有任务。从首页添加链接或文件。", "muted")
        layout.addWidget(self.empty)
        layout.addStretch()
        self.timer = QTimer(self)
        self.timer.setInterval(900)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        controller.changed.connect(self.refresh)
        controller.progress.connect(self.progress)
        self.refresh()

    def progress(self, job, data):
        if job in self.cards:
            self.live[job] = data
            widget, row = self.cards[job]
            widget.update_job(row, data, row["source"] in self.history_sources)

    def refresh(self):
        rows = self.ctrl.repo.snapshot()
        remaining = {row["id"] for row in rows}
        for job in self.cards.keys() - remaining:
            widget, _ = self.cards.pop(job)
            self.live.pop(job, None)
            self.layout.removeWidget(widget)
            widget.hide()
            widget.deleteLater()
        self.clear_button.setEnabled(any(row["state"] in FINISHED for row in rows))
        self.history_sources = {row["source"] for row in self.ctrl.repo.recent_parses()}
        self.empty.setVisible(not rows)
        for row in reversed(rows):
            job = row["id"]
            if job not in self.cards:
                widget = JobCard(lambda action, j=job: self.action(j, action),
                                 lambda _, source=row["source"]: self.reopen(source),
                                 lambda _, j=job: self.delete(j))
                self.layout.insertWidget(4, widget)
            else:
                widget, before = self.cards[job]
                if before["attempt"] != row["attempt"] or row["state"] not in ACTIVE:
                    self.live.pop(job, None)
            self.cards[job] = widget, row
            widget.update_job(row, self.live.get(job, {}), row["source"] in self.history_sources)

    def action(self, job, action):
        try:
            self.ctrl.action(job, action)
        except Exception:
            message(self, "操作未完成", "任务状态刚刚改变，请刷新后再试。")

    def delete(self, job):
        row = self.ctrl.repo.job(job)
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

    def clear_finished(self):
        if confirm(self, "清理已结束任务",
                   "将移除已完成、已取消和失败的任务记录。已保存的文件和暂停的任务会保留。", "清理"):
            try:
                self.ctrl.clear_finished_jobs()
            except Exception:
                message(self, "任务未清理", "请检查本机任务库是否可写。")
