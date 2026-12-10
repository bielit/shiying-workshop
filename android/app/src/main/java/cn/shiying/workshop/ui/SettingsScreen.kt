package cn.shiying.workshop.ui

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Intent
import android.net.Uri
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.ScrollState
import androidx.compose.foundation.relocation.BringIntoViewRequester
import androidx.compose.foundation.relocation.bringIntoViewRequester
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.text.selection.SelectionContainer
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.saveable.rememberSaveableStateHolder
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import cn.shiying.workshop.BuildConfig
import cn.shiying.workshop.PROJECT_URL
import cn.shiying.workshop.RELEASES_URL
import cn.shiying.workshop.WorkshopViewModel
import cn.shiying.workshop.OpenCategory
import cn.shiying.workshop.lan.PairOffer
import cn.shiying.workshop.torrent.TorrentPreferences
import cn.shiying.workshop.torrent.filterTrackers
import java.text.DateFormat
import java.util.Date

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun SettingsScreen(model: WorkshopViewModel, settings: Map<String, String>,
    pickCookies: (String) -> Unit, scan: () -> Unit, pickFolder: () -> Unit,
    queryOpenApps: (String, String?) -> List<Pair<String, String>>, modifier: Modifier = Modifier) {
    val manualSetting = settings["proxyMode"] == "manual"
    var manual by rememberSaveable(manualSetting) { mutableStateOf(manualSetting) }
    var proxy by rememberSaveable(settings["proxyAddress"]) { mutableStateOf(settings["proxyAddress"].orEmpty()) }
    var username by rememberSaveable(settings["proxyUser"]) { mutableStateOf(settings["proxyUser"].orEmpty()) }
    var password by remember { mutableStateOf("") }
    var domains by rememberSaveable(settings["cookieSites"]) {
        mutableStateOf(settings["cookieSites"]?.ifBlank { "x.com, twitter.com" } ?: "x.com, twitter.com")
    }
    var showManual by rememberSaveable { mutableStateOf(false) }
    var address by rememberSaveable { mutableStateOf("") }
    var code by remember { mutableStateOf("") }
    val paired = settings["pairDevice"]?.isNotBlank() == true
    LaunchedEffect(paired) { if (paired) { code = ""; showManual = false } }
    LaunchedEffect(Unit) { if (model.parserVersion == null) model.loadVersion() }

    val categories = listOf("常规与外观", "下载与路径", "磁力下载", "网络与登录", "联动与工具", "关于")
    val torrentCategory = 2
    var category by rememberSaveable { mutableIntStateOf(0) }
    var handledTorrentJump by rememberSaveable { mutableIntStateOf(0) }
    val drafts = rememberSaveableStateHolder()
    val torrentTab = remember { BringIntoViewRequester() }
    val needsTorrentJump = model.settingsJumpTorrentEpoch != handledTorrentJump
    LaunchedEffect(model.settingsJumpTorrentEpoch) {
        if (needsTorrentJump) category = torrentCategory
    }
    LaunchedEffect(category) {
        if (category == torrentCategory) {
            withFrameNanos { }
            torrentTab.bringIntoView()
        }
    }
    Column(modifier) {
        Row(Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()).padding(horizontal = 16.dp),
            horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            categories.forEachIndexed { index, label ->
                FilterChip(category == index, { category = index }, label = { Text(label) },
                    modifier = if (index == torrentCategory) Modifier.bringIntoViewRequester(torrentTab) else Modifier)
            }
        }
        key(category) {
            val scroll = rememberScrollState()
            LaunchedEffect(category, model.settingsJumpTorrentEpoch) {
                if (category == torrentCategory && needsTorrentJump) {
                    scroll.scrollTo(0)
                    handledTorrentJump = model.settingsJumpTorrentEpoch
                }
            }
            if (category == torrentCategory) {
                drafts.SaveableStateProvider("torrent") {
                    TorrentSettings(model, scroll, Modifier.fillMaxWidth().weight(1f))
                }
            } else Column(Modifier.fillMaxWidth().weight(1f).verticalScroll(scroll).padding(16.dp),
                verticalArrangement = Arrangement.spacedBy(12.dp)) {
                when (category) {
                    0 -> {
                        SectionCard {
                            Text("外观", style = MaterialTheme.typography.titleMedium)
                            ChoiceField("主题", listOf("system" to "跟随系统", "light" to "浅色", "dark" to "深色"),
                                settings["appearance"] ?: "system",
                                { it?.let { mode -> model.setAppearance(mode) } }, !model.busy)
                        }
                        OpenSettings(model, settings, queryOpenApps)
                    }
                    1 -> {
                        SectionCard {
                            Text("保存位置", style = MaterialTheme.typography.titleMedium)
                            ChoiceField("新成品", listOf("gallery" to "相册和音乐目录", "downloads" to "下载目录"),
                                settings["destination"] ?: "gallery", { model.destination(it == "downloads") }, !model.busy)
                            Secondary("文件会放进「拾影工坊」文件夹。")
                        }


                        FileDownloadSettings(model, settings, pickFolder)
                    }
                    3 -> {
                        SectionCard {
                            Text("网络代理", style = MaterialTheme.typography.titleMedium)
                            ChoiceField("联网方式", listOf("system" to "跟随系统", "manual" to "手动填写"),
                                if (manual) "manual" else "system", { manual = it == "manual" }, !model.busy)
                            if (manual) {
                                OutlinedTextField(proxy, { proxy = it }, Modifier.fillMaxWidth(), label = { Text("代理地址和端口") },
                                    placeholder = { Text("例如 127.0.0.1:7890") }, singleLine = true)
                                Secondary("请填写代理软件提供的地址和端口。127.0.0.1 指这部手机。")
                                OutlinedTextField(username, { username = it }, Modifier.fillMaxWidth(), label = { Text("代理用户名（选填）") },
                                    singleLine = true)
                                OutlinedTextField(password, { password = it }, Modifier.fillMaxWidth(), label = { Text("代理密码（选填）") },
                                    visualTransformation = PasswordVisualTransformation(),
                                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password), singleLine = true)
                            }
                            FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                Button(onClick = { model.setProxy(manual, proxy, username, password); password = "" },
                                    enabled = !model.busy) { Text("保存代理设置") }
                                OutlinedButton(onClick = model::testConnection, enabled = !model.busy) { Text("测试连接 X") }
                            }
                            model.testMessage?.let { Secondary(it) }
                        }

                        SectionCard {
                            Text("网站登录信息", style = MaterialTheme.typography.titleMedium)
                            val count = settings["cookieCount"]?.toIntOrNull() ?: 0
                            if (count > 0) Secondary("已保存 $count 条 · " + settings["cookieSites"].orEmpty())
                            else Secondary("遇到只对已登录用户开放的内容时，可以导入登录信息。")
                            OutlinedTextField(domains, { domains = it }, Modifier.fillMaxWidth(),
                                label = { Text("允许使用登录信息的网站") }, singleLine = true,
                                supportingText = { Text("多个域名用逗号隔开。") })
                            FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                FilledTonalButton(onClick = { pickCookies(domains) }, enabled = !model.busy) { Text("导入登录文件") }
                                if (count > 0) TextButton(onClick = model::clearCookies, enabled = !model.busy) { Text("清除登录信息") }
                            }
                        }
                    }
                    4 -> {
                        SectionCard {
                            Text("连接电脑", style = MaterialTheme.typography.titleMedium)
                            Secondary("仅在可信的家庭无线网使用。配对码、连接凭证和文件会在局域网里明文传输。")
                            if (paired) {
                                Text("已配对 · " + settings["pairHost"].orEmpty() + ":" + settings["pairPort"].orEmpty())
                                FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                    FilledTonalButton(onClick = { model.page = cn.shiying.workshop.Page.Library }) { Text("打开成品页") }
                                    TextButton(onClick = model::disconnect, enabled = !model.busy) { Text("断开连接") }
                                }
                            } else {
                                Secondary("先在电脑上打开「允许手机连接」，然后显示配对码。")
                                FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                    Button(onClick = scan, enabled = !model.busy) { Text("扫一扫配对") }
                                    OutlinedButton(onClick = { showManual = !showManual }, enabled = !model.busy) {
                                        Text(if (showManual) "收起手动输入" else "手动填写")
                                    }
                                }
                                if (showManual) {
                                    OutlinedTextField(address, { address = it }, Modifier.fillMaxWidth(), label = { Text("电脑地址和端口") },
                                        placeholder = { Text("例如 192.168.1.20:8765") }, singleLine = true)
                                    OutlinedTextField(code, { code = it.filter { c -> c in '0'..'9' }.take(6) }, Modifier.fillMaxWidth(),
                                        label = { Text("六位配对码") }, keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                                        singleLine = true)
                                    Button(onClick = { val attempt = code; model.pair { PairOffer.manual(address, attempt) } },
                                        enabled = !model.busy && code.length == 6 && address.isNotBlank()) { Text("连接电脑") }
                                }
                            }
                        }

                        SectionCard {
                            Text("网页解析器", style = MaterialTheme.typography.titleMedium)
                            Secondary("当前版本 · " + (model.parserVersion ?: "正在读取…"))
                            FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                FilledTonalButton(onClick = { model.updateParser(false) }, enabled = !model.busy) { Text("检查解析器更新") }
                                TextButton(onClick = { model.updateParser(true) }, enabled = !model.busy) { Text("恢复内置版") }
                            }
                        }
                    }
                    5 -> {
                        val context = LocalContext.current
                        fun openWebUrl(url: String) {
                            runCatching {
                                context.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)))
                            }.onFailure { model.message = "暂时打不开浏览器，可复制链接后手动访问。" }
                        }
                        fun copyUrl(url: String) {
                            context.getSystemService(ClipboardManager::class.java)
                                ?.setPrimaryClip(ClipData.newPlainText("项目地址", url))
                            model.message = "已复制项目地址"
                        }
                        SectionCard {
                            Text("关于拾影工坊", style = MaterialTheme.typography.titleLarge)
                            Text("当前版本 · v${BuildConfig.VERSION_NAME}", style = MaterialTheme.typography.titleMedium)
                            Secondary("本地优先的视频、文件与磁力下载和格式转换工具。")
                            SelectionContainer {
                                Secondary("项目地址：$PROJECT_URL")
                            }
                            FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                FilledTonalButton(onClick = { openWebUrl(PROJECT_URL) }) { Text("打开项目主页") }
                                OutlinedButton(onClick = { copyUrl(PROJECT_URL) }) { Text("复制项目地址") }
                            }
                        }

                        SectionCard {
                            Text("版本更新", style = MaterialTheme.typography.titleMedium)
                            Secondary("点击检查公开项目页是否有新版本发布，发现新版后可一键前往下载页。")
                            val update = model.updateResult
                            val error = model.updateError
                            FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                Button(onClick = model::checkUpdate, enabled = !model.checkingUpdate) {
                                    Text(if (model.checkingUpdate) "正在检查更新…" else "检查更新")
                                }
                                if (update?.hasUpdate == true) {
                                    FilledTonalButton(onClick = { openWebUrl(update.releaseUrl) }) { Text("前往下载页") }
                                } else if (error != null) {
                                    OutlinedButton(onClick = { openWebUrl(RELEASES_URL) }) { Text("打开发布页查看") }
                                }
                            }
                            when {
                                model.checkingUpdate -> Secondary("正在连接项目发布页核对最新版本…")
                                error != null -> Secondary(error)
                                update == null -> Secondary("尚未检查更新。")
                                update.hasUpdate -> {
                                    val published = if (update.publishedDate.isNotBlank()) "（发布于 ${update.publishedDate}）" else ""
                                    Text("发现新版本 v${update.latestVersion}$published", style = MaterialTheme.typography.bodyMedium)
                                    if (update.notes.isNotBlank()) Secondary("更新说明：\n${update.notes}")
                                }
                                else -> Secondary("当前已是最新版本（v${update.currentVersion.ifBlank { BuildConfig.VERSION_NAME }}）。")
                            }
                        }

                        val recentDiagnostic by model.recentDiagnostic.collectAsState()
                        SectionCard {
                            Text("排查与诊断", style = MaterialTheme.typography.titleMedium)
                            DiagnosticButton(recentDiagnostic, "查看最近排查日志")
                        }
                    }
                }
            }
        }
    }
}

internal fun hasUnsavedTorrentChanges(saved: TorrentPreferences, draft: TorrentPreferences?): Boolean =
    saved.copy(trackersUpdatedAt = null) != draft?.copy(trackersUpdatedAt = null)

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun TorrentSettings(model: WorkshopViewModel, scroll: ScrollState, modifier: Modifier) {
    val prefs by model.torrentPrefs.collectAsState()
    var wifiOnly by rememberSaveable(prefs.wifiOnly) { mutableStateOf(prefs.wifiOnly) }
    var seedMode by rememberSaveable(prefs.seedMode) { mutableStateOf(prefs.seedMode) }
    var shareRatio by rememberSaveable(prefs.shareRatio) { mutableStateOf(prefs.shareRatio.toString()) }
    var seedMinutes by rememberSaveable(prefs.seedMinutes) { mutableStateOf(prefs.seedMinutes.toString()) }
    var uploadLimit by rememberSaveable(prefs.uploadLimitKbps) { mutableStateOf(prefs.uploadLimitKbps.toString()) }
    var downloadLimit by rememberSaveable(prefs.downloadLimitKbps) { mutableStateOf(prefs.downloadLimitKbps.toString()) }
    var useProxy by rememberSaveable(prefs.useProxy) { mutableStateOf(prefs.useProxy) }
    val savedNodes = remember(prefs.trackers) { prefs.trackers.joinToString("\n") }
    var originalNodes by rememberSaveable { mutableStateOf<String?>(null) }
    var editedNodes by rememberSaveable { mutableStateOf<String?>(null) }
    val nodes = if (originalNodes == savedNodes) editedNodes ?: savedNodes else savedNodes
    LaunchedEffect(savedNodes) {
        if (originalNodes != savedNodes) {
            originalNodes = null
            editedNodes = null
        }
    }
    fun editNodes(value: String) {
        originalNodes = savedNodes
        editedNodes = value
    }
    val editable = !model.torrentPrefsSaving
    val moderate = seedMode == "moderate"
    val ratio = if (moderate) shareRatio.trim().replace(',', '.').toDoubleOrNull()?.takeIf { it in 0.1..100.0 } else prefs.shareRatio
    val minutes = if (moderate) seedMinutes.trim().toIntOrNull()?.takeIf { it in 1..43_200 } else prefs.seedMinutes
    val upload = uploadLimit.trim().toIntOrNull()?.takeIf { it in 0..1_000_000 }
    val download = downloadLimit.trim().toIntOrNull()?.takeIf { it in 0..1_000_000 }
    val nodeEntries = remember(nodes) { nodes.lineSequence().map(String::trim).filter(String::isNotEmpty).toList() }
    val normalizedNodes = remember(nodeEntries) { filterTrackers(nodeEntries) }
    val nodesValid = normalizedNodes.size == nodeEntries.size
    val nodesChanged = !nodesValid || normalizedNodes != prefs.trackers
    val draft: TorrentPreferences? = if (ratio != null && minutes != null && upload != null && download != null && nodesValid)
        prefs.copy(wifiOnly = wifiOnly, seedMode = seedMode, shareRatio = ratio, seedMinutes = minutes,
            uploadLimitKbps = upload, downloadLimitKbps = download, useProxy = useProxy,
            trackers = normalizedNodes, trackersUpdatedAt = if (nodesChanged) null else prefs.trackersUpdatedAt)
    else null
    val hasChanges = hasUnsavedTorrentChanges(prefs, draft)
    Column(modifier) {
        Column(Modifier.fillMaxWidth().weight(1f).verticalScroll(scroll).padding(16.dp)) {
            SectionCard {
                Text("磁力下载", style = MaterialTheme.typography.titleLarge)
                Text("磁力网络体检", style = MaterialTheme.typography.titleMedium)
                Secondary("约 5 秒快速检测当前网络、公开加速节点和全网寻源状态，不下载任何文件。")
                if (hasChanges) Secondary("体检和在线更新使用已保存的磁力设置。")
                Button(onClick = model::runTorrentDiagnosis, enabled = !model.torrentDiagnosing && editable) {
                    Text(if (model.torrentDiagnosing) "正在体检…" else "一键网络体检")
                }
                model.torrentDiagnosis?.let { report ->
                    for (item in report.items) {
                        Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                            val (label, tone) = when (item.level) {
                                "ok" -> "正常" to BadgeTone.Positive
                                "warn" -> "注意" to BadgeTone.Attention
                                "error" -> "受阻" to BadgeTone.Problem
                                else -> "说明" to BadgeTone.Neutral
                            }
                            StatusBadge(label, tone)
                            Text(item.title, style = MaterialTheme.typography.titleSmall)
                        }
                        Secondary(item.detail)
                    }
                    val colors = MaterialTheme.colorScheme
                    val (background, foreground) = when (report.level) {
                        "error" -> colors.errorContainer to colors.onErrorContainer
                        "warn" -> colors.tertiaryContainer to colors.onTertiaryContainer
                        else -> colors.surfaceVariant to colors.onSurfaceVariant
                    }
                    Surface(Modifier.fillMaxWidth(), shape = MaterialTheme.shapes.medium, color = background, contentColor = foreground) {
                        Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                            Text("综合建议", style = MaterialTheme.typography.titleSmall)
                            Text(report.summary, style = MaterialTheme.typography.bodyMedium)
                        }
                    }
                }
                HorizontalDivider()
                Text("省电与省流量", style = MaterialTheme.typography.titleMedium)
                TorrentSwitch("仅在无线网络下下载", wifiOnly, { wifiOnly = it }, editable)
                Secondary("切到手机流量时自动暂停磁力任务，连回无线网络后自动继续。")
                HorizontalDivider()
                Text("做种与限速", style = MaterialTheme.typography.titleMedium)
                ChoiceField("做种模式", listOf("stop" to "下完即停", "moderate" to "适度回馈", "forever" to "持续做种"),
                    seedMode, { seedMode = it ?: seedMode }, editable)
                if (moderate) {
                    TorrentNumberField("分享比上限", shareRatio, { shareRatio = it }, editable, "请输入 0.1 到 100。",
                        ratio != null, KeyboardType.Decimal)
                    TorrentNumberField("最长做种时间（分钟）", seedMinutes, { seedMinutes = it }, editable,
                        "请输入 1 到 43200 分钟。", minutes != null)
                }
                TorrentNumberField("上传限速（千字节/秒）", uploadLimit, { uploadLimit = it }, editable,
                    "请输入 0 到 1000000。填 0 表示不限速。", upload != null)
                TorrentNumberField("下载限速（千字节/秒）", downloadLimit, { downloadLimit = it }, editable,
                    "请输入 0 到 1000000。", download != null)
                HorizontalDivider()
                Text("连接方式与公开加速节点", style = MaterialTheme.typography.titleMedium)
                TorrentSwitch("使用软件的代理设置", useProxy, { useProxy = it }, editable)
                Secondary("默认直接联网，更快找到下载节点，也不占用代理流量。如需使用代理，请勾选此项。")
                OutlinedTextField(nodes, ::editNodes, Modifier.fillMaxWidth(),
                    label = { Text("公开加速节点") }, placeholder = { Text("使用内置节点") },
                    supportingText = { Text(if (nodesValid) "每行填写一个地址。留空使用内置节点。"
                        else "有地址无效、重复或数量过多。请检查后重试。") },
                    minLines = 3, maxLines = 6, isError = !nodesValid, enabled = editable && !model.torrentTrackersRefreshing)
                val updated = prefs.trackersUpdatedAt?.let { DateFormat.getDateTimeInstance().format(Date(it)) }
                Secondary(updated?.let { "最近更新时间 $it" } ?: "暂未在线更新")
                if (nodesChanged) Secondary("先保存或撤回节点改动，再在线更新。")
                FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    OutlinedButton(onClick = model::refreshTorrentTrackers, enabled = editable && !model.torrentTrackersRefreshing && !nodesChanged) {
                        Text(if (model.torrentTrackersRefreshing) "正在更新…" else "更新加速节点")
                    }
                    TextButton(onClick = { editNodes("") }, enabled = editable && !model.torrentTrackersRefreshing && nodes.isNotBlank()) {
                        Text("恢复默认")
                    }
                }
            }
        }
        if (hasChanges || model.torrentPrefsSaving) {
            Surface(Modifier.fillMaxWidth(), tonalElevation = 2.dp) {
                Column {
                    HorizontalDivider()
                    Row(Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 4.dp),
                        horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                        Text(if (draft == null) "请检查填写内容" else "磁力设置尚未保存",
                            Modifier.weight(1f), style = MaterialTheme.typography.labelLarge)
                        TextButton(onClick = {
                            wifiOnly = prefs.wifiOnly
                            seedMode = prefs.seedMode
                            shareRatio = prefs.shareRatio.toString()
                            seedMinutes = prefs.seedMinutes.toString()
                            uploadLimit = prefs.uploadLimitKbps.toString()
                            downloadLimit = prefs.downloadLimitKbps.toString()
                            useProxy = prefs.useProxy
                            originalNodes = null
                            editedNodes = null
                        }, enabled = editable) { Text("撤销") }
                        Button(onClick = { draft?.let(model::saveTorrentPreferences) },
                            enabled = editable && !model.torrentTrackersRefreshing && !model.torrentDiagnosing && draft != null) {
                            Text(if (model.torrentPrefsSaving) "正在保存…" else "保存设置")
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun TorrentSwitch(label: String, checked: Boolean, onChange: (Boolean) -> Unit, enabled: Boolean) {
    Row(Modifier.fillMaxWidth().heightIn(min = 48.dp)
        .toggleable(checked, enabled = enabled, role = Role.Switch, onValueChange = onChange),
        horizontalArrangement = Arrangement.spacedBy(8.dp),
        verticalAlignment = Alignment.CenterVertically) {
        Text(label, Modifier.weight(1f))
        Switch(checked, onCheckedChange = null, enabled = enabled)
    }
}

@Composable
private fun TorrentNumberField(label: String, value: String, onChange: (String) -> Unit, enabled: Boolean,
    guidance: String, valid: Boolean, keyboard: KeyboardType = KeyboardType.Number) {
    OutlinedTextField(value, onChange, Modifier.fillMaxWidth(), label = { Text(label) }, singleLine = true,
        keyboardOptions = KeyboardOptions(keyboardType = keyboard), enabled = enabled, isError = !valid,
        supportingText = if (valid) null else { { Text(guidance) } })
}

@Composable
private fun OpenSettings(model: WorkshopViewModel, settings: Map<String, String>,
    queryOpenApps: (String, String?) -> List<Pair<String, String>>) {
    var category by rememberSaveable { mutableStateOf<OpenCategory?>(null) }
    SectionCard {
        Text("默认打开方式", style = MaterialTheme.typography.titleMedium)
        val modes = listOf("system" to "跟随系统默认", "chooser" to "每次询问打开方式", "custom" to "使用指定应用")
        val currentMode = settings["openMode"]?.takeIf { mode -> modes.any { it.first == mode } } ?: "system"
        ChoiceField("打开策略", modes, currentMode, { it?.let(model::setOpenMode) }, !model.busy)
        for (type in OpenCategory.entries) {
            val current = settings[type.settingsKey + "Label"]?.ifBlank { null }
                ?: settings[type.settingsKey]?.ifBlank { null } ?: "跟随系统默认"
            OutlinedButton(onClick = { category = type }, enabled = !model.busy, modifier = Modifier.fillMaxWidth()) {
                Text("${type.caption} · $current")
            }
        }
    }
    category?.let { type ->
        OpenAppDialog(type.caption, type.mime, null, queryOpenApps,
            onDismiss = { category = null },
            onApp = { app, _ -> model.setOpenApp(type, app); category = null },
            onReset = { model.setOpenApp(type, null); category = null },
            selectedPackage = settings[type.settingsKey])
    }
}
