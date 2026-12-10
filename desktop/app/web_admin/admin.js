"use strict";

const $ = (id) => document.getElementById(id);
const api = "/api/admin/v1";
const terminal = new Set(["completed", "failed", "cancelled", "rejected"]);
const stages = {
  queued: "排队", running: "运行中", probing: "解析中", probe: "解析中", extract: "提取中",
  download: "下载中", downloading: "下载中", waiting_convert: "等待转码", converting: "转码中",
  convert: "转码中", publish: "发布中", publishing: "发布中", retry_wait: "等待重试",
  paused: "已暂停", pausing: "暂停中", cancelling: "取消中", cancelled: "已取消",
  completed: "成功", rejected: "已拦截", failed: "失败", connect: "连接中", connection: "连接测试",
};
const kinds = {bot: "机器人", console: "管理试跑", desktop: "桌面", lan: "手机"};
const actions = {deliver: "交付", inspect: "解析摸底", probe_url: "链接解析", convert_local: "本地转码",
  probe_local: "本地预览", download_and_convert: "下载成品", download_file: "文件下载",
  probe_file: "直链解析", test_connection: "连接测试"};
const guards = [
  ["maxSizeMb", "单件体积上限（MB）", 10, 500], ["maxDurationSeconds", "原始时长上限（秒）", 1, 7200],
  ["reuseSeconds", "复用窗口（秒，0 关闭）", 0, 3600], ["requestsPerMinute", "全局每分钟接单", 1, 600],
  ["keyPerMinute", "每钥匙每分钟接单", 1, 600], ["callerPerMinute", "每来源每分钟接单", 1, 600],
  ["maxConcurrent", "自动化总并发", 1, 8], ["callerConcurrent", "每来源并发", 1, 8],
  ["ttlMinutes", "临时区有效期（分钟）", 1, 1440], ["tempQuotaMb", "临时区总容量（MB）", 100, 51200],
];

let csrf = "", page = "overview", online = false, busy = false, polling = false;
let lastUpdate = 0, accepting = true, revision = null, focusJob = "", activeAsset = "";
let temporary = {assets: [], count: 0, sizeBytes: 0};
let queueDigest = "", tempDigest = "";
const expanded = new Set();

function node(tag, content, className) {
  const item = document.createElement(tag);
  if (content !== undefined) item.textContent = content;
  if (className) item.className = className;
  return item;
}

function control(text, handler, {danger = false, write = false, inactive = false} = {}) {
  const button = node("button", text, danger ? "danger" : "");
  button.type = "button";
  if (write) button.dataset.write = "";
  if (inactive) button.dataset.inactive = "";
  button.disabled = inactive || (write && (!online || busy));
  button.addEventListener("click", handler);
  return button;
}

function updateWrites() {
  for (const button of document.querySelectorAll("[data-write]")) {
    button.disabled = !online || busy || button.hasAttribute("data-inactive");
  }
}

function connection(isOnline) {
  online = isOnline;
  if (isOnline) lastUpdate = Date.now();
  const time = lastUpdate ? new Date(lastUpdate).toLocaleTimeString("zh-CN") : "等待连接";
  $("connection").textContent = (isOnline ? "已连接 · " : "连接中断 · 上次更新 ") + time;
  updateWrites();
}

function notice(message, error = false) {
  $("notice").hidden = !message;
  $("notice").textContent = message;
  $("notice").classList.toggle("error", error);
}

function gate(note = "") {
  csrf = "";
  $("console").hidden = true;
  $("logout").hidden = true;
  $("gate").hidden = false;
  $("login-note").textContent = note;
  $("token").value = "";
  if ($("one-time").open) $("one-time").close();
  $("temp-list").replaceChildren();
  $("queue-list").replaceChildren();
  $("key-list").replaceChildren();
  queueDigest = tempDigest = "";
  activeAsset = focusJob = "";
  expanded.clear();
}

async function request(path, method = "GET", data, contentType) {
  const headers = {};
  if (method !== "GET" && csrf) headers["X-CSRF-Token"] = csrf;
  let body;
  if (data !== undefined) {
    headers["Content-Type"] = contentType || "application/json";
    body = contentType ? data : JSON.stringify(data);
  }
  let response;
  try {
    response = await fetch(api + path, {method, headers, body, cache: "no-store", redirect: "error"});
  } catch (error) {
    connection(false);
    throw new Error("暂时无法连接引擎。");
  }
  const payload = response.status === 204 ? null : await response.json();
  if (!response.ok) {
    if (response.status === 401 && csrf) gate("管理会话已失效，请重新登录。");
    const retry = response.headers.get("Retry-After");
    const message = payload?.error?.message || "引擎暂时无法处理请求。";
    const error = new Error(retry ? message + " 剩余 " + retry + " 秒。" : message);
    error.status = response.status;
    throw error;
  }
  if (csrf) connection(true);
  return payload;
}

function start(session) {
  csrf = session.csrfToken;
  $("version").textContent = "拾影工坊 · 引擎 " + session.version;
  $("gate").hidden = true;
  $("console").hidden = false;
  $("logout").hidden = false;
  notice("");
  navigate("overview");
}

function navigate(next) {
  page = next;
  notice("");
  for (const section of document.querySelectorAll("[data-section]")) section.hidden = section.id !== next;
  for (const button of document.querySelectorAll("[data-page]")) {
    if (button.dataset.page === next) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  if (next === "settings") loadSettings().catch((error) => notice(error.message, true));
  else poll();
}

async function poll() {
  if (!csrf || document.hidden || polling || busy) return;
  const current = page;
  polling = true;
  try {
    const data = await request("/" + (current === "settings" ? "overview" : current));
    if (!csrf || current !== page) return;
    if (current === "overview") renderOverview(data);
    if (current === "queue") renderQueue(data.jobs);
    if (current === "temp") renderTemp(data);
    if (current === "settings") renderTools(data);
  } catch (error) {
    if (csrf && error.status) notice(error.message, true);
  } finally {
    polling = false;
  }
}

async function mutate(action) {
  if (busy || !online) return;
  busy = true;
  notice("");
  updateWrites();
  try {
    await action();
  } catch (error) {
    if (csrf) notice(error.message, true);
  } finally {
    busy = false;
    updateWrites();
    poll();
  }
}

function confirmAction(title, detail, caption) {
  const dialog = $("confirm");
  $("confirm-title").textContent = title;
  $("confirm-detail").textContent = detail;
  $("confirm-ok").textContent = caption;
  dialog.returnValue = "cancel";
  dialog.showModal();
  return new Promise((resolve) => dialog.addEventListener("close",
    () => resolve(dialog.returnValue === "ok"), {once: true}));
}

function showToken(token, title) {
  $("token-title").textContent = title;
  $("token-note").textContent = "";
  $("token").value = token;
  $("one-time").showModal();
  $("token").select();
}

async function copy(text, input) {
  if (navigator.clipboard && window.isSecureContext) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const field = input || node("textarea");
  if (!input) {
    field.value = text;
    field.setAttribute("aria-label", "待复制文本");
    document.body.append(field);
  }
  field.select();
  const copied = document.execCommand("copy");
  if (!input) field.remove();
  if (!copied) throw new Error("浏览器禁止自动复制，请手动选中并复制。");
}

function bytes(value) {
  for (const [scale, unit] of [[1024 ** 3, "GB"], [1024 ** 2, "MB"], [1024, "KB"]]) {
    if (value >= scale) return (value / scale).toFixed(1).replace(/\.0$/, "") + " " + unit;
  }
  return value + " B";
}

function date(value) {
  return value ? new Date(value).toLocaleString("zh-CN", {hour12: false}) : "—";
}

function renderOverview(view) {
  accepting = view.accepting;
  $("torrent-overview").textContent = torrentStatus(view);
  $("engine-status").textContent = view.running ? "引擎正在运行" : "引擎正在停止";
  $("intake-status").textContent = accepting ? "正在接收新订单" : "已暂停接收新订单";
  $("intake").textContent = accepting ? "暂停接单" : "恢复接单";
  $("queued").textContent = view.queued;
  $("running").textContent = view.runningCount;
  $("usage").textContent = bytes(view.tempBytes) + " / " + bytes(view.tempLimitBytes);
  $("quota").max = view.tempLimitBytes;
  $("quota").value = view.tempBytes;
  for (const key of ["accepted", "completed", "reused", "rejected"]) $(key).textContent = view.today[key];
  $("version").textContent = "拾影工坊 · 引擎 " + view.appVersion;
}

function renderQueue(jobs) {
  const digest = JSON.stringify(jobs);
  if (digest === queueDigest && !focusJob) return;
  queueDigest = digest;
  const list = $("queue-list");
  const rows = jobs.map((job) => {
    const row = node("article", undefined, "record");
    row.id = "job-" + job.jobId;
    row.tabIndex = -1;
    const label = node("div");
    label.append(node("p", job.title || (actions[job.action] || "任务"), "record-title"),
      node("p", (kinds[job.kind] || "任务") + " · " + date(job.updatedAt), "caption"));
    const progress = node("div", undefined, "record-data");
    const received = job.progress.receivedBytes;
    const rate = job.progress.bytesPerSecond;
    const message = (stages[job.stage] || stages[job.state] || "处理中") + (job.reused ? " · 已复用" : "");
    progress.append(node("p", [message, received == null ? "" : bytes(received),
      rate > 0 ? bytes(rate) + "/s" : ""].filter(Boolean).join(" · ")));
    if (job.percent != null) {
      const bar = node("progress");
      bar.max = 100;
      bar.value = job.percent;
      bar.setAttribute("aria-label", "任务进度 " + job.percent + "%");
      progress.append(bar);
    }
    const buttons = node("div", undefined, "actions");
    if (!terminal.has(job.state) && job.state !== "cancelling") {
      buttons.append(control("取消", () => mutate(() => request("/queue/" + job.jobId + "/cancel", "POST", {})), {write: true}));
    }
    if (terminal.has(job.state)) {
      buttons.append(control("移除记录", () => mutate(() => request("/queue/" + job.jobId, "DELETE")), {write: true}));
    }
    const diagnostic = job.diagnostic;
    const text = ["阶段 " + (stages[diagnostic.stage] || diagnostic.stage), "追踪号 " + diagnostic.traceId,
      diagnostic.summary, ...diagnostic.details].filter(Boolean).join("\n");
    const details = node("details", undefined, "record-details");
    details.open = expanded.has(job.jobId);
    details.addEventListener("toggle", () => {
      if (details.open) expanded.add(job.jobId);
      else expanded.delete(job.jobId);
    });
    details.append(node("summary", "排查详情"), node("pre", text),
      control("复制排查详情", async () => {
        try { await copy(text); notice("排查详情已复制。"); }
        catch (error) { notice(error.message, true); }
      }));
    row.append(label, progress, buttons, details);
    return row;
  });
  const focused = document.activeElement;
  const focusedRow = focused?.closest(".record");
  const focusedId = focusedRow && list.contains(focusedRow) ? focusedRow.id : "";
  const focusIndex = focusedId ? [...focusedRow.querySelectorAll("button, summary")].indexOf(focused) : -1;
  list.replaceChildren(...(rows.length ? rows : [node("p", "队列暂无任务。可以贴入链接试跑。", "empty")]));
  if (focusJob && $("job-" + focusJob)) {
    $("job-" + focusJob).focus({preventScroll: true});
    $("job-" + focusJob).scrollIntoView({block: "nearest"});
    focusJob = "";
  } else if (focusedId && $(focusedId)) {
    const replacement = $(focusedId);
    const options = [...replacement.querySelectorAll("button, summary")];
    const next = options[focusIndex];
    (next?.textContent === focused.textContent ? next : replacement).focus({preventScroll: true});
  }
}

function remaining() {
  for (const time of $("temp-list").querySelectorAll("time")) {
    const seconds = Math.max(0, Math.ceil((Date.parse(time.dateTime) - Date.now()) / 1000));
    time.textContent = seconds === 0 ? "已到期" : seconds >= 3600
      ? Math.floor(seconds / 3600) + " 小时 " + Math.floor(seconds % 3600 / 60) + " 分钟"
      : Math.floor(seconds / 60) + " 分 " + seconds % 60 + " 秒";
  }
}

function renderTemp(view) {
  temporary = view;
  $("temp-total").textContent = view.count + " 件 · " + bytes(view.sizeBytes);
  $("clear-temp").toggleAttribute("data-inactive", view.count === 0);
  updateWrites();
  const digest = JSON.stringify(view.assets);
  if (digest === tempDigest) return remaining();
  tempDigest = digest;
  const rows = view.assets.map((asset) => {
    const row = node("article", undefined, "record");
    const name = node("div");
    name.append(node("p", asset.title, "record-title"),
      node("p", asset.role === "cover" ? "封面" : asset.extension.toUpperCase(), "caption"));
    const meta = node("div", undefined, "record-data");
    const time = node("time");
    time.dateTime = asset.assetExpiresAt;
    meta.append(node("p", bytes(asset.sizeBytes) + " · 复用 " + asset.reuseCount + " 次"), time);
    const buttons = node("div", undefined, "actions");
    const player = node("div", undefined, "player");
    const closePlayer = (current) => {
      current.replaceChildren();
      current.hidden = true;
    };
    player.hidden = true;
    if (asset.previewable) {
      const toggle = control("在线试播", () => {
        const opened = !player.hidden;
        document.querySelectorAll(".player").forEach(closePlayer);
        document.querySelectorAll("[data-preview]").forEach((item) => {
          item.textContent = "在线试播";
          item.setAttribute("aria-expanded", "false");
        });
        activeAsset = opened ? "" : asset.assetId;
        if (opened) return;
        const media = node(asset.mime.startsWith("video/") ? "video" : "audio");
        media.controls = true;
        media.preload = "metadata";
        media.src = asset.contentUrl;
        media.setAttribute("aria-label", "试播 " + asset.title);
        player.append(media);
        player.hidden = false;
        toggle.textContent = "收起试播";
        toggle.setAttribute("aria-expanded", "true");
      });
      toggle.dataset.preview = asset.assetId;
      toggle.setAttribute("aria-expanded", "false");
      buttons.append(toggle);
    }
    const download = node("a", "下载", "button");
    download.href = asset.contentUrl + "?download=1";
    download.download = "";
    buttons.append(download, control("清理", async () => {
      if (await confirmAction("清理临时成品", "将清理「" + asset.title + "」及同一订单关联的临时文件。", "清理")) {
        mutate(async () => reportCleanup(await request("/temp/" + asset.assetId, "DELETE")));
      }
    }, {danger: true, write: true}));
    row.append(name, meta, buttons, player);
    return row;
  });
  $("temp-list").replaceChildren(...(rows.length ? rows : [node("p", "交付成品会在这里保留到有效期届满。", "empty")]));
  if (activeAsset) document.querySelector('[data-preview="' + CSS.escape(activeAsset) + '"]')?.click();
  remaining();
}

function reportCleanup(result) {
  notice("已清理 " + result.deleted + " 件，等待当前读取结束 " + result.pending + " 件。");
}

function renderKeys(keys) {
  const rows = keys.map((key) => {
    const row = node("article", undefined, "record");
    const name = node("div");
    name.append(node("p", key.note, "record-title"), node("p", key.mask, "caption"));
    const dates = node("div");
    dates.append(node("p", key.revoked ? "已吊销" : "有效"),
      node("p", date(key.revokedAt || key.createdAt), "caption"));
    const buttons = node("div", undefined, "actions");
    if (!key.revoked) {
      buttons.append(control("换发", async () => {
        if (await confirmAction("换发小钥匙", "旧钥匙及其下载链接会立即失效。", "换发")) {
          mutate(async () => {
            const result = await request("/keys/" + key.id + "/rotate", "POST", {});
            showToken(result.token, "新的机器人小钥匙");
            await loadKeys();
          });
        }
      }, {write: true}), control("吊销", async () => {
        if (await confirmAction("吊销小钥匙", "「" + key.note + "」将立即失去访问权限。", "吊销")) {
          mutate(async () => { await request("/keys/" + key.id, "DELETE"); await loadKeys(); });
        }
      }, {danger: true, write: true}));
    }
    row.append(name, dates, buttons);
    return row;
  });
  $("key-list").replaceChildren(...(rows.length ? rows : [node("p", "签发小钥匙后，机器人即可开始派单。", "empty")]));
}

async function loadKeys() {
  renderKeys((await request("/keys")).keys);
}

function renderX(status) {
  const domains = Object.entries(status.domains).map(([name, count]) => name + " " + count + " 条");
  $("x-status").textContent = domains.length ? domains.join(" · ") + " · 更新于 " + date(status.updatedAt) : "尚未保存 X 登录凭证。";
  $("clear-x").toggleAttribute("data-inactive", !domains.length);
  updateWrites();
}

function torrentStatus(view) {
  const tools = view.torrentTools;
  if (!tools) return "";
  const state = tools.installing ? "正在安装" : tools.ready ? "已启用" : tools.bundledAvailable ? "有离线包可启用" : "未启用";
  return "磁力下载扩展包 · " + state + " · " + view.torrentActiveCount + " 个进行中任务";
}

function renderTools(view) {
  $("torrent-settings").textContent = torrentStatus(view);
  const state = view.mediaTools;
  const detail = state.installing ? " · " + state.message
    + (state.percent == null ? "" : " " + state.percent + "%") : "";
  $("media-tools").textContent = "拾影工坊 v" + view.version + " · 音视频扩展包" + " · " + state.sourceLabel + detail;
}

function applySettings(view) {
  renderTools(view);
  const listener = view.listener;
  const access = {loopback: "本机", lan: "局域网", public: "公网"}[listener.mode];
  const bound = listener.running ? " · " + listener.address + ":" + listener.port
    + (listener.tls ? " · HTTPS" : " · HTTP") + " · " + listener.baseUrl : " · 监听未启动";
  $("listener").textContent = access + bound;
  $("credentials").textContent = (view.credentials.passwordSet ? "已设置管理员口令" : "尚未设置管理员口令")
    + (view.credentials.adminKey ? " · 大钥匙 " + view.credentials.adminKey.mask : " · 尚未签发大钥匙");
  revision = view.guardrails.settingsRevision;
  $("guard-revision").textContent = "配置修订 " + revision;
  for (const [key] of guards) $("guard").elements[key].value = view.guardrails[key];
  $("guard").elements.allowMagnetIntake.checked = view.guardrails.allowMagnetIntake;
  $("proxy").elements.mode.value = view.proxy.mode;
  $("proxy").elements.address.value = view.proxy.address;
}

async function loadSettings() {
  const [settings, keys, x] = await Promise.all([request("/settings"), request("/keys"), request("/x-login/status")]);
  if (page === "settings" && csrf) {
    applySettings(settings);
    renderKeys(keys.keys);
    renderX(x);
  }
}

function trialFields() {
  const form = $("trial").elements;
  const deliver = form.action.value === "deliver";
  const media = form.sourceType.value === "media";
  $("preset-field").hidden = $("media-field").hidden = !(deliver && media);
  $("size-field").hidden = !deliver;
}

const theme = $("theme");
try { theme.value = localStorage.getItem("shiying-theme") || "system"; } catch {}
if (!theme.value) theme.value = "system";
document.documentElement.dataset.theme = theme.value;
theme.addEventListener("change", () => {
  document.documentElement.dataset.theme = theme.value;
  try { localStorage.setItem("shiying-theme", theme.value); } catch {}
});

for (const [name, title, min, max] of guards) {
  const label = node("label", title);
  const field = node("input");
  Object.assign(field, {name, type: "number", min, max, step: 1, required: true});
  label.append(field);
  $("guard-fields").append(label);
}
for (const button of document.querySelectorAll("[data-page]")) {
  button.addEventListener("click", () => navigate(button.dataset.page));
}

$("login").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = form.querySelector("button");
  button.disabled = true;
  $("login-note").textContent = "正在验证凭据…";
  try {
    start(await request("/login", "POST", Object.fromEntries(new FormData(form))));
    form.reset();
  } catch (error) {
    $("login-note").textContent = error.message;
  } finally {
    button.disabled = false;
  }
});
$("logout").onclick = () => mutate(async () => { await request("/logout", "POST"); gate("已退出管理台。"); });
$("intake").onclick = () => mutate(async () => {
  const result = await request("/intake", "PATCH", {accepting: !accepting});
  accepting = result.accepting;
  notice(accepting ? "已恢复接单。" : "已暂停新订单，在途任务继续运行。");
});
$("trial").onchange = trialFields;
$("trial").onsubmit = (event) => {
  event.preventDefault();
  const form = event.currentTarget.elements;
  const data = {action: form.action.value, url: form.url.value.trim(), sourceType: form.sourceType.value, waitSeconds: 0};
  if (data.action === "deliver") {
    if (data.sourceType === "media") {
      data.presetId = form.presetId.value;
      if (form.mediaId.value.trim()) data.mediaId = form.mediaId.value.trim();
    }
    if (form.maxSizeMb.value) data.maxSizeMb = Number(form.maxSizeMb.value);
  }
  mutate(async () => {
    focusJob = (await request("/trials", "POST", data)).jobId;
    notice("已提交试跑，正在队列中追踪。");
  });
};
$("clear-temp").onclick = async () => {
  const {count, sizeBytes} = temporary;
  if (await confirmAction("清空机器人临时区", "将清理 " + count + " 件临时文件，共 " + bytes(sizeBytes) + "。", "清空")) {
    mutate(async () => reportCleanup(await request("/temp", "DELETE", {count, sizeBytes})));
  }
};
$("rotate-admin").onsubmit = (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const {password, rotateKey} = form.elements;
  const data = {rotateKey: rotateKey.checked};
  if (password.value) data.password = password.value;
  mutate(async () => {
    const result = await request("/admin-credential/rotate", "POST", data);
    form.reset();
    gate("凭据已更新，请重新登录。");
    if (result.token) showToken(result.token, "新的管理员大钥匙");
  });
};
$("issue").onsubmit = (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  mutate(async () => {
    const key = await request("/keys", "POST", {note: form.elements.note.value});
    form.reset();
    showToken(key.token, "新的机器人小钥匙");
    await loadKeys();
  });
};
$("one-time").addEventListener("close", () => { $("token").value = ""; });
$("copy-token").onclick = async () => {
  try { await copy($("token").value, $("token")); $("token-note").textContent = "已复制。"; }
  catch (error) { $("token-note").textContent = error.message; }
};
$("guard").onsubmit = (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const changes = Object.fromEntries(guards.map(([key]) => [key, Number(form.elements[key].value)]));
  changes.allowMagnetIntake = form.elements.allowMagnetIntake.checked;
  mutate(async () => {
    try {
      applySettings(await request("/settings", "PATCH", {...changes, settingsRevision: revision}));
      notice("护栏已保存。");
    } catch (error) {
      if (error.status === 409) {
        await loadSettings();
        throw new Error("另一处已更新护栏。已载入最新值，请核对后再保存。");
      }
      throw error;
    }
  });
};
$("reload-settings").onclick = () => loadSettings().then(() => notice("已刷新配置。"),
  (error) => notice(error.message, true));
$("proxy").onsubmit = (event) => {
  event.preventDefault();
  const form = event.currentTarget.elements;
  mutate(async () => {
    const mode = form.mode.value;
    let address = form.address.value.trim();
    if (mode === "manual" && (form.user.value || form.password.value)) {
      const url = new URL(address);
      url.username = form.user.value;
      url.password = form.password.value;
      address = url.href;
    }
    await request("/proxy", "PUT", {mode, address});
    form.user.value = form.password.value = "";
    await loadSettings();
    notice("代理已保存。");
  });
};
$("test-proxy").onclick = () => mutate(async () => {
  $("proxy-result").textContent = "正在测试已保存的代理设置…";
  try {
    const result = await request("/proxy/test", "POST", {});
    $("proxy-result").textContent = (result.handshake ? "握手成功" : "握手失败") + " · 成功 " + result.successes
      + " 次" + (result.medianMs == null ? "" : " · 中位耗时 " + result.medianMs + " 毫秒");
  } catch (error) {
    $("proxy-result").textContent = error.message;
  }
});
$("upload-x").onsubmit = (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const file = form.elements.file.files[0];
  if (!file || file.size > 5 * 1024 * 1024) return notice("请选择 5 MB 以内的凭证文本。", true);
  mutate(async () => {
    renderX(await request("/x-login", "PUT", file, "text/plain; charset=utf-8"));
    form.reset();
    notice("X 登录凭证已覆盖。");
  });
};
$("clear-x").onclick = async () => {
  if (await confirmAction("清除 X 登录凭证", "后续任务将不再使用已保存的 X 登录凭证。", "清除")) {
    mutate(async () => renderX(await request("/x-login", "DELETE")));
  }
};

document.addEventListener("visibilitychange", poll);
setInterval(poll, 2000);
request("/session").then(start).catch((error) => gate(error.status === 401 ? "" : error.message));
