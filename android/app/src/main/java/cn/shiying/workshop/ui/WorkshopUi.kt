package cn.shiying.workshop.ui

import android.content.ClipData
import android.content.ClipboardManager
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.text.selection.SelectionContainer
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveableStateHolder
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import cn.shiying.workshop.Diagnostic
import cn.shiying.workshop.DirectoryTarget
import cn.shiying.workshop.OpenCategory
import cn.shiying.workshop.Page
import cn.shiying.workshop.R
import cn.shiying.workshop.WorkshopViewModel
import cn.shiying.workshop.data.LocalAsset
import cn.shiying.workshop.data.LocalJob
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun WorkshopUi(model: WorkshopViewModel, paste: () -> Unit, pickMedia: () -> Unit, pickTorrent: () -> Unit,
    pickCookies: (String) -> Unit, scan: () -> Unit, open: (String, String, OpenCategory, Boolean, String?) -> Unit,
    queryOpenApps: (String, String?) -> List<Pair<String, String>>,
    assetDirectory: (LocalAsset) -> DirectoryTarget, openDirectory: (DirectoryTarget) -> Unit,
    share: (String, String) -> Unit, pickFolder: () -> Unit, windowFocused: Boolean,
    detectClipboard: () -> Unit, localAction: (LocalJob, String) -> Unit) {
    val settings by model.app.repo.settings.collectAsState()
    val jobs by model.app.repo.jobs.collectAsState()
    val assets by model.app.repo.assets.collectAsState()
    val snackbars = remember { SnackbarHostState() }
    val savedPages = rememberSaveableStateHolder()
    val epoch = model.syncEpoch()
    val paired = settings["pairDevice"]?.isNotBlank() == true
    LaunchedEffect(model.page, windowFocused, settings["clipboardDetect"]) {
        if (model.page == Page.Home && windowFocused && settings["clipboardDetect"] != "false") detectClipboard()
    }
    LaunchedEffect(model.message) {
        val value = model.message ?: return@LaunchedEffect
        snackbars.showSnackbar(value, withDismissAction = true)
        if (model.message == value) model.message = null
    }
    LaunchedEffect(settings["pairDevice"], epoch, model.page) {
        if (model.page == Page.Queue) model.observeComputer(settings["pairDevice"], epoch)
    }
    BackHandler(enabled = model.page != Page.Home) { model.page = Page.Home }
    val destinations = listOf(Page.Home to R.drawable.ic_home, Page.Convert to R.drawable.ic_convert,
        Page.Queue to R.drawable.ic_queue,
        Page.Library to R.drawable.ic_library, Page.Settings to R.drawable.ic_settings)
    BoxWithConstraints(Modifier.fillMaxSize()) {
        val wide = maxWidth >= 720.dp
        Scaffold(
            containerColor = MaterialTheme.colorScheme.background,
            topBar = {
                val barColors = TopAppBarDefaults.topAppBarColors(containerColor = MaterialTheme.colorScheme.background)
                if (model.page == Page.Preview) TopAppBar(title = { Text(model.page.label) }, colors = barColors,
                    navigationIcon = { TextButton(onClick = { model.page = Page.Home }) { Text("返回") } })
                else TopAppBar(title = { Text(if (model.page == Page.Home) stringResource(R.string.app_name) else model.page.label) }, colors = barColors)
            },
            snackbarHost = { if (model.activeTorrentSheetId == null) SnackbarHost(snackbars) },
            bottomBar = {
                if (!wide && model.page != Page.Preview) NavigationBar {
                    for ((page, icon) in destinations) NavigationBarItem(
                        selected = model.page == page, onClick = { model.page = page },
                        icon = { Icon(painterResource(icon), null) }, label = { Text(page.label) })
                }
            }
        ) { inner ->
            Row(Modifier.padding(inner).fillMaxSize().imePadding()) {
                if (wide && model.page != Page.Preview) NavigationRail {
                    for ((page, icon) in destinations) NavigationRailItem(
                        selected = model.page == page, onClick = { model.page = page },
                        icon = { Icon(painterResource(icon), null) }, label = { Text(page.label) })
                }
                Box(Modifier.weight(1f).fillMaxHeight(), contentAlignment = Alignment.TopCenter) {
                    val modifier = Modifier.widthIn(max = 720.dp).fillMaxSize()
                    savedPages.SaveableStateProvider(model.page.name) {
                        when (model.page) {
                            Page.Home -> ScrollBody(modifier) { HomeScreen(model, settings, paste, pickTorrent) }
                            Page.Convert -> ConvertScreen(model, pickMedia, modifier)
                            Page.Preview -> key(model.preview.firstOrNull()?.key) { PreviewScreen(model, paired, modifier) }
                            Page.Queue -> QueueScreen(model, jobs, assets, paired, localAction, modifier)
                            Page.Library -> LibraryScreen(model, assets, settings, paired, open,
                                queryOpenApps, assetDirectory, openDirectory, share, modifier)
                            Page.Settings -> SettingsScreen(model, settings, pickCookies, scan, pickFolder, queryOpenApps, modifier)
                        }
                    }
                }
            }
        }
    }
    model.activeTorrentSheetId?.let { id ->
        key(id) { TorrentSheet(model, id, settings, snackbars) }
    }
}

@Composable
internal fun OpenAppDialog(title: String, mime: String, uri: String?,
    query: (String, String?) -> List<Pair<String, String>>, onDismiss: () -> Unit,
    onApp: (Pair<String, String>, Boolean) -> Unit, onChooser: (() -> Unit)? = null,
    onReset: (() -> Unit)? = null, selectedPackage: String? = null) {
    val apps by produceState<List<Pair<String, String>>?>(null, mime, uri) {
        value = withContext(Dispatchers.IO) { query(mime, uri) }
    }
    var rememberApp by remember { mutableStateOf(false) }
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text(title) },
        text = {
            Column {
                if (onChooser != null) {
                    TextButton(onClick = onChooser) { Text("系统应用选择器") }
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Checkbox(checked = rememberApp, onCheckedChange = { rememberApp = it })
                        Text("设为这类文件的默认应用")
                    }
                }
                if (onReset != null) TextButton(onClick = onReset) { Text("恢复系统默认") }
                val available = apps
                when {
                    available == null -> Secondary("正在查找应用…")
                    available.isEmpty() -> Secondary("没有找到支持此类型的应用。")
                    else -> androidx.compose.foundation.lazy.LazyColumn(Modifier.heightIn(max = 280.dp)) {
                        items(available.size, key = { available[it].first }) { index ->
                            val app = available[index]
                            TextButton(onClick = { onApp(app, rememberApp) }, Modifier.fillMaxWidth()) {
                                Text(if (selectedPackage == app.first) "${app.second}（已选）" else app.second)
                            }
                        }
                    }
                }
            }
        },
        confirmButton = { TextButton(onClick = onDismiss) { Text("关闭") } }
    )
}

@Composable
fun ScrollBody(modifier: Modifier, content: @Composable ColumnScope.() -> Unit) {
    Column(modifier.verticalScroll(rememberScrollState()).padding(horizontal = 16.dp, vertical = 12.dp),
        verticalArrangement = Arrangement.spacedBy(16.dp), content = content)
}

@Composable
fun SectionCard(highlighted: Boolean = false, content: @Composable ColumnScope.() -> Unit) {
    val colors = MaterialTheme.colorScheme
    OutlinedCard(Modifier.fillMaxWidth(), shape = MaterialTheme.shapes.large,
        border = BorderStroke(if (highlighted) 2.dp else 1.dp, if (highlighted) colors.primary else colors.outlineVariant),
        colors = CardDefaults.outlinedCardColors(containerColor = if (highlighted) colors.primaryContainer else colors.surface)) {
        Column(Modifier.padding(18.dp), verticalArrangement = Arrangement.spacedBy(9.dp), content = content)
    }
}

@Composable
fun Secondary(text: String) {
    Text(text, color = MaterialTheme.colorScheme.onSurfaceVariant, style = MaterialTheme.typography.bodyMedium)
}

@Composable
fun Problem(text: String) {
    Text(text, color = MaterialTheme.colorScheme.error, style = MaterialTheme.typography.bodyMedium)
}

@Composable
internal fun DiagnosticButton(diagnostic: Diagnostic?, label: String = "查看排查详情") {
    var open by remember { mutableStateOf(false) }
    TextButton(onClick = { open = true }) { Text(label) }
    if (!open) return

    val context = LocalContext.current
    var copied by remember { mutableStateOf(false) }
    val details = diagnostic?.let {
        val stage = when (it.stage) {
            "extract" -> "解析网页"
            "download" -> "下载"
            "probe" -> "检查媒体"
            "convert" -> "转格式"
            "publish" -> "保存"
            "ipc" -> "准备任务"
            "connection" -> "测试连接"
            else -> it.stage.ifBlank { "未知" }
        }
        val route = when (it.proxyMode) {
            "system" -> "跟随系统"
            "manual" -> "手动代理"
            "direct" -> "直连"
            else -> "—"
        }
        val cookies = when (it.hasCookies) {
            true -> "已携带"
            false -> "未携带"
            null -> "未知"
        }
        "处理阶段：$stage\n网站：${it.host.ifBlank { "—" }}\n网络线路：$route\n登录凭证：$cookies\n\n" +
            "底层原始信息 [${it.rawType.ifBlank { "—" }}]\n${it.rawSummary.ifBlank { "—" }}\n\n" +
            "诊断步骤\n" + it.trace.joinToString("\n").ifBlank { "该次任务未写入逐步日志，请参考上方原始信息。" }
    }
    AlertDialog(
        onDismissRequest = { open = false },
        title = { Text("排查详情") },
        text = {
            SelectionContainer {
                Text(details ?: "暂无排查日志。", Modifier.heightIn(max = 360.dp)
                    .verticalScroll(rememberScrollState()))
            }
        },
        confirmButton = {
            if (details != null) TextButton(onClick = {
                val clipboard = context.getSystemService(ClipboardManager::class.java)
                clipboard.setPrimaryClip(ClipData.newPlainText("排查详情", details))
                copied = true
            }) { Text(if (copied) "已复制" else "一键复制") }
        },
        dismissButton = { TextButton(onClick = { open = false }) { Text("关闭") } }
    )
}

@Composable
fun ChoiceField(label: String, options: List<Pair<String?, String>>, selected: String?,
    onSelect: (String?) -> Unit, enabled: Boolean = true) {
    var expanded by remember { mutableStateOf(false) }
    LaunchedEffect(enabled) { if (!enabled) expanded = false }
    Box {
        OutlinedButton(onClick = { expanded = true }, enabled = enabled && options.size > 1) {
            Text(label + " · " + (options.firstOrNull { it.first == selected }?.second ?: "请选择"))
        }
        DropdownMenu(expanded, onDismissRequest = { expanded = false }) {
            options.forEach { (value, label) ->
                DropdownMenuItem(text = { Text(label) }, onClick = { expanded = false; onSelect(value) })
            }
        }
    }
}
