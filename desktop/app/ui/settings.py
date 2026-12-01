import re
import threading
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout,
                               QHBoxLayout, QLineEdit, QScrollArea, QSpinBox, QVBoxLayout, QWidget)
from shared.engine.policy import parse_cookies
from shared.engine.extract import SilentLogger

from ..config import FFMPEG, FFPROBE, FROZEN, OPEN_MODES, THEME_MODES, relative_folder
from ..repository import uid
from .appearance import apply_theme
from .common import button, card, files, label, message, open_path, open_program, page, valid_open_program

MODES = {"system": "跟随系统代理", "manual": "手动填写代理地址", "direct": "直连"}


class SettingsView(QWidget):
    browser_result = Signal(bool)

    def __init__(self, controller, repair):
        super().__init__()
        self.ctrl = controller
        self.repair = repair
        pane, layout = page("设置", "管理界面外观、保存位置、网络和本机工具。")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(pane)
        outer.addWidget(scroll)

        appearance, options = card()
        self.theme = QComboBox()
        self.theme.setAccessibleName("界面外观")
        for mode, caption in THEME_MODES.items():
            self.theme.addItem(caption, mode)
        self.theme.setCurrentIndex(self.theme.findData(controller.settings.get("themeMode")))
        appearance_label = label("界面外观", "sectionTitle")
        appearance_label.setBuddy(self.theme)
        options.addWidget(appearance_label)
        options.addWidget(self.theme)
        layout.addWidget(appearance)
        self.theme.currentIndexChanged.connect(self.set_theme)

        folder, save = card()
        save.addWidget(label("默认保存目录", "sectionTitle"))
        self.folder = label(controller.settings.get("destination"), "muted", True)
        save.addWidget(self.folder)
        row = QHBoxLayout()
        row.addWidget(button("选择目录", self.pick))
        row.addWidget(button("打开目录", lambda: open_path(self, self.folder.text())))
        row.addStretch()
        save.addLayout(row)
        layout.addWidget(folder)
        layout.addWidget(self.open_settings())
        layout.addWidget(self.download_settings())

        network, net = card()
        net.addWidget(label("网络代理", "sectionTitle"))
        self.mode = QComboBox()
        self.mode.setAccessibleName("代理模式")
        for key, text in MODES.items():
            self.mode.addItem(text, key)
        self.mode.setCurrentIndex(self.mode.findData(controller.settings.get("proxyMode")))
        self.address = QLineEdit(controller.settings.get("proxyAddress"))
        self.address.setAccessibleName("手动代理地址")
        self.address.setPlaceholderText("例如 http://127.0.0.1:7890")
        self.address.setEchoMode(QLineEdit.EchoMode.Password)
        self.mode.currentIndexChanged.connect(self.proxy_state)
        net.addWidget(self.mode)
        net.addWidget(self.address)
        self.proxy_state()
        row = QHBoxLayout()
        row.addWidget(button("应用设置", self.save_proxy))
        self.test_button = button("测试连接（推特）", self.test, "soft")
        row.addWidget(self.test_button)
        row.addStretch()
        net.addLayout(row)
        self.result = label("", "muted", True)
        net.addWidget(self.result)
        layout.addWidget(network)
        controller.connection.connect(self.test_result)

        credentials, credentials_form = card()
        credentials_form.addWidget(label("推特登录凭证", "sectionTitle"))
        credentials_form.addWidget(label("仅用于读取你已正常登录且可以观看的视频。凭证会加密保存在本机。", "muted", True))
        self.cookie_status = label("", "muted", True)
        credentials_form.addWidget(self.cookie_status)
        row = QHBoxLayout()
        row.addWidget(button("导入凭证文件", self.import_file))
        self.export_button = button("导出给手机用", self.export_file, "soft")
        row.addWidget(self.export_button)
        self.clear_button = button("清空凭证", self.clear)
        row.addWidget(self.clear_button)
        row.addStretch()
        credentials_form.addLayout(row)
        row = QHBoxLayout()
        self.browser = QComboBox()
        self.browser.setAccessibleName("用于导入凭证的浏览器")
        for display, key in (("微软浏览器", "edge"), ("谷歌浏览器", "chrome"), ("火狐浏览器", "firefox")):
            self.browser.addItem(display, key)
        row.addWidget(self.browser)
        self.browser_button = button("从本机浏览器导入", self.import_browser)
        row.addWidget(self.browser_button)
        row.addStretch()
        credentials_form.addLayout(row)
        layout.addWidget(credentials)
        self.browser_result.connect(self.browser_finished)
        self.refresh_cookies()

        tools, tool_form = card()
        tool_form.addWidget(label("本机工具", "sectionTitle"))
        status = label("正在检查……", "muted")
        tool_form.addWidget(status)
        if not FROZEN:
            actions = QHBoxLayout()
            actions.addWidget(button("修复本地工具", repair))
            actions.addStretch()
            tool_form.addLayout(actions)
        layout.addWidget(tools)
        layout.addStretch()
        if FFMPEG.is_file() and FFPROBE.is_file():
            status.setText("媒体转换工具已就绪。")
        else:
            status.setText("媒体转换工具不完整，请重新解压便携包。" if FROZEN
                           else "媒体转换工具不完整，请点修复。")

    def open_settings(self):
        pane, body = card()
        body.addWidget(label("默认打开方式", "sectionTitle"))
        self.open_mode = QComboBox()
        self.open_mode.setAccessibleName("默认打开策略")
        for mode, caption in OPEN_MODES.items():
            self.open_mode.addItem(caption, mode)
        body.addWidget(self.open_mode)
        self.open_programs = {}
        for key, caption in (("video", "视频默认程序"), ("audio", "音频默认程序"), ("file", "通用文件默认程序")):
            row = QHBoxLayout()
            row.addWidget(label(caption))
            current = label("", "muted", True)
            clear = button("清除恢复默认", lambda _, k=key: self.save_open_program(k, ""))
            choose = button("选择程序", lambda _, k=key: self.choose_open_program(k))
            choose.setAccessibleName("选择" + caption)
            clear.setAccessibleName("清除" + caption)
            row.addWidget(current, 1)
            row.addWidget(choose)
            row.addWidget(clear)
            body.addLayout(row)
            self.open_programs[key] = (current, clear)
        self.reload_open_settings()
        self.ctrl.changed.connect(self.reload_open_settings)
        self.open_mode.currentIndexChanged.connect(lambda: self.save_open_settings(openMode=self.open_mode.currentData()))
        return pane

    def reload_open_settings(self):
        settings = self.ctrl.settings
        self.open_mode.blockSignals(True)
        self.open_mode.setCurrentIndex(self.open_mode.findData(settings.get("openMode")))
        self.open_mode.blockSignals(False)
        for key, (current, clear) in self.open_programs.items():
            path = settings.get("openApps")[key]
            current.setText(Path(path).name if path else "跟随系统默认")
            current.setToolTip(path)
            clear.setEnabled(bool(path))

    def save_open_settings(self, **changes):
        try:
            self.ctrl.settings.update(**changes)
        except OSError:
            message(self, "无法保存默认打开方式", "请检查本机设置文件是否可写。")
        self.reload_open_settings()

    def save_open_program(self, category, path):
        self.save_open_settings(openApps=self.ctrl.settings.get("openApps") | {category: path})

    def choose_open_program(self, category):
        path = open_program(self)
        if path:
            if valid_open_program(path):
                self.save_open_program(category, path)
            else:
                message(self, "无法使用该程序", "请选择仍可访问的 Windows 程序 (.exe)。")

    def download_settings(self):
        settings = self.ctrl.settings
        pane, body = card()
        body.addWidget(label("多线程下载与路径管理", "sectionTitle"))
        form = QFormLayout()
        for key, caption, low, high in (("downloadThreads", "默认线程数", 1, 16),
                                        ("downloadRetries", "每片重试次数", 0, 10)):
            spin = QSpinBox()
            spin.setRange(low, high)
            spin.setValue(settings.get(key))
            spin.valueChanged.connect(lambda value, k=key: self.save_download_settings(**{k: value}))
            form.addRow(caption, spin)
        body.addLayout(form)
        automatic = QCheckBox("按后缀自动分文件夹")
        automatic.setChecked(settings.get("autoSortBySuffix"))
        automatic.toggled.connect(lambda checked: self.save_download_settings(autoSortBySuffix=checked))
        body.addWidget(automatic)
        self.default_path = QComboBox()
        self.paths = QComboBox()
        self.rules = QComboBox()
        self.path_details = label("", "muted", True)
        self.rule_details = label("", "muted", True)
        form = QFormLayout()
        form.addRow("默认文件下载路径", self.default_path)
        body.addLayout(form)
        for title, choices, detail, key in (
            ("常用保存路径", self.paths, self.path_details, "savedPaths"),
            ("按后缀自定义保存路径", self.rules, self.rule_details, "suffixRules"),
        ):
            body.addWidget(label(title, "sectionTitle"))
            choices.setAccessibleName(title)
            body.addWidget(choices)
            body.addWidget(detail)
            row = QHBoxLayout()
            row.addWidget(button("新增", lambda _, k=key: self.edit_download_row(k)))
            row.addWidget(button("编辑", lambda _, k=key: self.edit_download_row(k, current=True)))
            row.addWidget(button("删除", lambda _, k=key: self.delete_download_row(k)))
            row.addStretch()
            body.addLayout(row)
        self.paths.currentIndexChanged.connect(self.download_details)
        self.rules.currentIndexChanged.connect(self.download_details)
        self.reload_download_settings()
        self.default_path.currentIndexChanged.connect(
            lambda: self.save_download_settings(savedPathId=self.default_path.currentData()))
        return pane

    def save_download_settings(self, **changes):
        try:
            self.ctrl.settings.update(**changes)
        except OSError:
            message(self, "无法保存设置", "请检查项目文件夹的写入权限。")
            return False
        self.ctrl.changed.emit()
        return True

    def reload_download_settings(self):
        settings = self.ctrl.settings
        for combo, key in ((self.default_path, "savedPaths"), (self.paths, "savedPaths"),
                           (self.rules, "suffixRules")):
            previous = settings.get("savedPathId") if combo is self.default_path else combo.currentData()
            combo.blockSignals(True)
            combo.clear()
            if combo is self.default_path:
                combo.addItem("跟随影音默认目录", None)
            for row in settings.get(key):
                combo.addItem(row["name"], row["id"])
            combo.setCurrentIndex(max(0, combo.findData(previous)))
            combo.blockSignals(False)
        self.download_details()

    def download_details(self, *_):
        settings = self.ctrl.settings
        paths = {p["id"]: p for p in settings.get("savedPaths")}
        path = paths.get(self.paths.currentData())
        self.path_details.setText(path["path"] if path else "还没有收藏目录。")
        rule = next((r for r in settings.get("suffixRules") if r["id"] == self.rules.currentData()), None)
        if rule:
            target = rule["targetPath"]
            base = paths[target]["name"] if target in paths else target or "默认文件下载路径"
            folder = base + (f' / {rule["subfolder"]}' if rule["subfolder"] else "")
            prefixes = "未匹配后缀" if "*" in rule["extensions"] else "、".join(rule["extensions"])
            self.rule_details.setText(f"{prefixes} → {folder}")
        else:
            self.rule_details.setText("尚未配置后缀规则。")

    def edit_download_row(self, key, current=False):
        settings = self.ctrl.settings
        favorite = key == "savedPaths"
        entries = settings.get(key)
        combo = self.paths if favorite else self.rules
        old = next((r for r in entries if r["id"] == combo.currentData()), None) if current else None
        if current and old is None:
            return
        paths = settings.get("savedPaths")
        dialog = QDialog(self)
        dialog.setWindowTitle("常用保存路径" if favorite else "后缀规则")
        dialog.resize(500, 220)
        body = QVBoxLayout(dialog)
        form = QFormLayout()
        body.addLayout(form)
        name = QLineEdit(old["name"] if old else "")
        form.addRow("名称", name)
        target = QLineEdit()
        if not favorite:
            extensions = QLineEdit(", ".join(old["extensions"]) if old else "")
            extensions.setPlaceholderText("例如 zip, 7z，或 * 匹配其他")
            form.addRow("文件后缀", extensions)
            base = QComboBox()
            base.addItem("默认文件下载路径", "")
            for path in paths:
                base.addItem(path["name"], path["id"])
            base.addItem("指定绝对目录", None)
            previous = old["targetPath"] if old else ""
            index = base.findData(previous)
            base.setCurrentIndex(index if index >= 0 else base.count() - 1)
            target.setText(previous if index < 0 else "")
            form.addRow("目标位置", base)
            subfolder = QLineEdit(old["subfolder"] if old else "")
            form.addRow("目标子目录（选填）", subfolder)
        elif old:
            target.setText(old["path"])
        browse = button("浏览", lambda: self.choose_download_folder(dialog, target))
        target_row = QHBoxLayout()
        target_row.addWidget(target)
        target_row.addWidget(browse)
        form.addRow("绝对目录", target_row)
        if not favorite:
            def target_state():
                target.setEnabled(base.currentData() is None)
                browse.setEnabled(target.isEnabled())
            base.currentIndexChanged.connect(target_state)
            target_state()
        error = label("", "muted", True)
        body.addWidget(error)
        row = QHBoxLayout()
        body.addLayout(row)

        def submit():
            row_id = old["id"] if old else uid()
            try:
                display = name.text().strip()
                if not display:
                    raise ValueError("请输入名称。")
                value = {"id": row_id, "name": display}
                if favorite or base.currentData() is None:
                    path = Path(target.text().strip())
                    if not path.is_absolute():
                        raise ValueError("请填写绝对目录或使用「浏览」。")
                    path_value = str(path.resolve())
                else:
                    path_value = base.currentData()
                if favorite:
                    value["path"] = path_value
                else:
                    suffixes = list(dict.fromkeys(s.lstrip(".") for s in
                        re.split(r"[,，\s]+", extensions.text().strip().lower()) if s))
                    if not suffixes or any(not re.fullmatch(r"\*|[\w+-]+", ext) for ext in suffixes):
                        raise ValueError("请输入用逗号分隔的后缀。")
                    child = subfolder.text().strip()
                    relative_folder(child)
                    value.update(extensions=suffixes, targetPath=path_value, subfolder=child)
            except (OSError, ValueError) as exc:
                error.setText(str(exc))
                return
            updated = [value if r["id"] == row_id else r for r in entries] if old else [*entries, value]
            if self.save_download_settings(**{key: updated}):
                self.reload_download_settings()
                combo.setCurrentIndex(combo.findData(row_id))
                dialog.accept()

        row.addStretch()
        row.addWidget(button("取消", dialog.reject))
        row.addWidget(button("保存", submit, "primary"))
        dialog.exec()

    @staticmethod
    def choose_download_folder(dialog, target):
        selected = files(dialog, "选择下载目录", "", directory=True)
        if selected:
            target.setText(selected[0])

    def delete_download_row(self, key):
        settings = self.ctrl.settings
        favorite = key == "savedPaths"
        selected = (self.paths if favorite else self.rules).currentData()
        entries = settings.get(key)
        old = next((r for r in entries if r["id"] == selected), None)
        if old is None:
            return
        changes = {key: [r for r in entries if r["id"] != selected]}
        if favorite:
            changes["suffixRules"] = [r | {"targetPath": old["path"]} if r["targetPath"] == selected else r
                                      for r in settings.get("suffixRules")]
            if settings.get("savedPathId") == selected:
                changes["savedPathId"] = None
        if self.save_download_settings(**changes):
            self.reload_download_settings()

    def set_theme(self):
        mode = self.theme.currentData()
        try:
            self.ctrl.settings.update(themeMode=mode)
        except OSError:
            self.theme.blockSignals(True)
            self.theme.setCurrentIndex(self.theme.findData(self.ctrl.settings.get("themeMode")))
            self.theme.blockSignals(False)
            message(self, "外观设置保存失败", "请检查设置文件是否可写。")
            return
        apply_theme(QApplication.instance(), mode)

    def pick(self):
        result = files(self, "选择作品保存目录", "", directory=True)
        if result:
            try:
                self.ctrl.settings.update(destination=result[0])
                self.folder.setText(result[0])
            except OSError:
                message(self, "无法保存设置", "请检查项目文件夹的写入权限。")

    def proxy_state(self):
        self.address.setEnabled(self.mode.currentData() == "manual")

    def save_proxy(self):
        try:
            self.ctrl.set_proxy(self.mode.currentData(), self.address.text().strip())
            self.address.setText(self.ctrl.settings.get("proxyAddress"))
            self.result.setText("代理设置已保存。")
            return True
        except Exception:
            self.result.setText("无法保存代理。请检查代理地址和端口。")
            return False

    def test(self):
        if not self.save_proxy():
            return
        try:
            self.ctrl.test_connection()
            self.result.setText("正在尝试连接推特……")
            self.test_button.setEnabled(False)
        except Exception:
            self.result.setText("无法开始测试，请稍后重试。")

    def test_result(self, result):
        self.test_button.setEnabled(True)
        text = result["message"]
        if result.get("medianMs") is not None:
            text += f" 典型响应耗时 {result['medianMs']:.0f} 毫秒。"
        self.result.setText(text)

    def refresh_cookies(self):
        try:
            rows = self.ctrl.cookies()
            self.cookie_status.setText("已保存 " + "、".join(f"{host}（{count} 条）" for host, count in sorted(rows.items()))
                                       if rows else "尚未保存推特登录凭证。")
            self.export_button.setEnabled(bool(rows))
            self.clear_button.setEnabled(bool(rows))
        except Exception:
            self.cookie_status.setText("无法读取凭证，请重新导入，或点击清空。")
            self.export_button.setEnabled(False)
            self.clear_button.setEnabled(True)

    def import_file(self):
        result = files(self, "导入登录凭证文本", "凭证文本 (*.txt);;所有文件 (*)")
        if result:
            try:
                self.ctrl.import_cookies(result[0])
                self.refresh_cookies()
            except Exception:
                message(self, "无法导入凭证", "请选择含推特登录记录的标准凭证文本，并确认它仍有效。")

    def export_file(self):
        text = self.ctrl.secrets.read("cookies.dpapi")
        if not text:
            message(self, "尚未保存凭证", "请先导入或从本机浏览器读取推特登录凭证。")
            return
        default_path = str(Path(self.ctrl.settings.get("destination")) / "x-cookies.txt")
        target, _ = QFileDialog.getSaveFileName(
              self, "导出推特登录凭证给手机用", default_path, "凭证文本 (*.txt)",
              options=QFileDialog.Option.DontUseNativeDialog)
        if not target:
            return
        try:
            Path(target).write_text(text.rstrip("\n") + "\n", encoding="utf-8")
            message(self, "导出完成", f"已导出到：\n{target}\n\n传到手机后在手机端「设置 → 导入登录信息」选择此文件即可。用完建议删掉明文临时文件以保护账号安全。")
        except OSError:
            message(self, "导出失败", "无法写入所选位置，请换一个可写入的文件夹再试。")

    def clear(self):
        try:
            self.ctrl.secrets.clear("cookies.dpapi")
            self.refresh_cookies()
        except OSError:
            message(self, "凭证没有清空", "请检查项目文件夹的写入权限。")

    def import_browser(self):
        choice = self.browser.currentData()
        self.browser_button.setEnabled(False)
        self.export_button.setEnabled(False)
        self.clear_button.setEnabled(False)
        self.cookie_status.setText("正在读取所选浏览器的推特登录凭证……")

        def read():
            try:
                from yt_dlp import YoutubeDL
                with YoutubeDL({"cookiesfrombrowser": (choice,), "logger": SilentLogger()},
                               auto_init=False) as ydl:
                    lines = ["# Netscape HTTP Cookie File"]
                    for entry in ydl.cookiejar:
                        domain = entry.domain.lstrip(".")
                        if domain not in ("x.com", "twitter.com") and not domain.endswith((".x.com", ".twitter.com")):
                            continue
                        expiry = str(max(0, int(entry.expires)) if entry.expires else 0)
                        path = entry.path or "/"
                        if any(ord(ch) < 32 or ord(ch) == 127 or ch == ";" for ch in path + (entry.value or "")):
                            continue
                        lines.append("\t".join((entry.domain, "TRUE" if entry.domain.startswith(".") else "FALSE",
                            path, "TRUE" if entry.secure else "FALSE", expiry,
                            entry.name, entry.value or "")))
                text = "\n".join(lines)
                if not self.ctrl.cookie_summary(parse_cookies(text, ["x.com", "twitter.com"])):
                    raise ValueError
                self.ctrl.secrets.write("cookies.dpapi", text)
                self.browser_result.emit(True)
            except Exception:
                self.browser_result.emit(False)

        threading.Thread(target=read, daemon=True).start()

    def browser_finished(self, ok):
        self.browser_button.setEnabled(True)
        self.refresh_cookies()
        if not ok:
            message(self, "无法读取浏览器凭证", "请确认浏览器里已登录推特并关闭浏览器后再试。也可以导入凭证文本。")
