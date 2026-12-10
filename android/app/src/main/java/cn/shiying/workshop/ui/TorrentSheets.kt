package cn.shiying.workshop.ui

import android.net.Uri
import android.os.StatFs
import android.os.SystemClock
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import cn.shiying.workshop.DownloadDestination
import cn.shiying.workshop.WorkshopViewModel
import cn.shiying.workshop.defaultDownloadPaths
import cn.shiying.workshop.filenameExtension
import cn.shiying.workshop.matchesSearch
import cn.shiying.workshop.savedDownloadPaths
import cn.shiying.workshop.torrent.TorrentFileEntry
import cn.shiying.workshop.torrent.TorrentLiveStats
import cn.shiying.workshop.torrent.TorrentTask
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext

internal fun torrentWaitingDiagnosis(listPeers: Int, handshakedPeers: Int, usingProxy: Boolean): String = when {
    handshakedPeers > 0 ->
        "已连接 $handshakedPeers 个分享来源，正在等待文件清单。"
    listPeers >= 10 && usingProxy ->
        "已通过代理找到 $listPeers 个可能的下载来源，目前还没有分享者回应。这条资源可能已无人分享。"
    listPeers >= 10 ->
        "已找到 $listPeers 个可能的下载来源，目前还没有分享者回应。可以稍后重试，或在磁力设置里开启代理后再试。"
    usingProxy ->
        "通过当前代理暂未找到下载来源。请检查代理是否支持磁力下载，或在磁力设置里关闭代理后重试。"
    else ->
        "暂未找到下载来源。可以在磁力设置里做一次网络体检，或换个网络重试。"
}

internal fun filterTorrentFiles(files: List<TorrentFileEntry>, search: String, extension: String): List<TorrentFileEntry> {
    val suffix = extension.trim().removePrefix(".")
    return files.filter { file ->
        !file.isPad && matchesSearch(search, file.relPath) && (suffix.isBlank() ||
            filenameExtension(file.relPath.substringAfterLast('/')).equals(suffix, ignoreCase = true))
    }
}

internal fun updateTorrentSelection(selected: Set<Int>, visible: List<TorrentFileEntry>, checked: Boolean): Set<Int> {
    val indices = visible.filterNot { it.isPad }.map { it.fileIndex }.toSet()
    return if (checked) selected + indices else selected - indices
}

internal fun torrentSelectionSummary(files: List<TorrentFileEntry>, selected: Set<Int>): Pair<Int, Long> {
    val chosen = files.filter { !it.isPad && it.fileIndex in selected }
    return chosen.size to chosen.sumOf { it.sizeBytes }
}

internal fun TorrentTask.canRetryTorrentMetadata() =
    sourceKind == "magnet" && !policy.manifest && userIntent != "cancel" &&
        contentState in setOf("metadata", "queued", "failed")

@Composable
internal fun TorrentSheet(model: WorkshopViewModel, taskId: String, settings: Map<String, String>,
    snackbars: SnackbarHostState) {
    val tasks by model.torrentTasks.collectAsState()
    val live by model.torrentStats.collectAsState()
    val notice by model.torrentNotice.collectAsState()
    val task = tasks.firstOrNull { it.id == taskId }
    val pending = model.torrentCommandPending(taskId)
    Dialog(onDismissRequest = model::closeTorrentSheet,
        properties = DialogProperties(usePlatformDefaultWidth = false, decorFitsSystemWindows = false)) {
        BoxWithConstraints(Modifier.fillMaxSize().safeDrawingPadding().imePadding().padding(horizontal = 16.dp, vertical = 8.dp),
            contentAlignment = Alignment.Center) {
            val selection = task?.contentState == "awaiting_selection"
            val waiting = task?.canRetryTorrentMetadata() == true
            val heightLimit = if (selection) maxHeight * 0.78f else maxHeight
            Surface(Modifier.widthIn(max = 520.dp).fillMaxWidth().heightIn(max = heightLimit).wrapContentHeight(),
                shape = MaterialTheme.shapes.extraLarge) {
                Column {
                    Row(Modifier.fillMaxWidth().padding(start = 16.dp, end = 6.dp),
                        verticalAlignment = Alignment.CenterVertically) {
                        Text(if (selection) "选择下载文件" else if (waiting) "获取文件清单" else "磁力任务",
                            Modifier.weight(1f), style = MaterialTheme.typography.titleLarge)
                        TextButton(onClick = model::closeTorrentSheet) { Text("关闭") }
                    }
                    HorizontalDivider()
                    when {
                        task == null -> Text("任务暂时无法查看。", Modifier.padding(16.dp))
                        selection -> TorrentSelection(model, task, settings, pending)
                        waiting -> TorrentWaiting(model, task, live[taskId], notice, pending)
                        else -> LazyColumn(contentPadding = PaddingValues(16.dp)) {
                            item { TorrentTaskCard(task, live[taskId], null, model, showDetails = false) }
                        }
                    }
                }
            }
            SnackbarHost(snackbars, Modifier.align(Alignment.BottomCenter).widthIn(max = 520.dp).fillMaxWidth())
        }
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun TorrentWaiting(model: WorkshopViewModel, task: TorrentTask, stats: TorrentLiveStats?,
    notice: String?, pending: Boolean) {
    val blocked = when {
        stats?.wifiPaused == true -> "任务已暂停，连上无线网络后可以继续。"
        task.errorMessage != null -> task.errorMessage
        task.userIntent == "pause" -> "任务已暂停，可重新获取文件清单。"
        else -> notice
    }
    var elapsed by remember(task.id, model.torrentRetryEpoch, blocked) { mutableIntStateOf(0) }
    LaunchedEffect(task.id, model.torrentRetryEpoch, blocked) {
        if (blocked == null) {
            val started = SystemClock.elapsedRealtime()
            while (true) {
                delay(1_000)
                elapsed = ((SystemClock.elapsedRealtime() - started) / 1_000).toInt()
            }
        }
    }
    val candidates = stats?.listPeers ?: 0
    val connected = stats?.handshakedPeers ?: 0
    Column(Modifier.verticalScroll(rememberScrollState()).padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(8.dp)) {
        Text(task.title, style = MaterialTheme.typography.titleMedium, maxLines = 2, overflow = TextOverflow.Ellipsis)
        if (blocked != null) {
            StatusBadge("获取清单受阻", BadgeTone.Attention)
            Problem(blocked)
        } else {
            LinearProgressIndicator(Modifier.fillMaxWidth())
            val progress = if (candidates > 0 || connected > 0) "找到 $candidates 个可能来源，已连接 $connected 个"
                else "正在查找下载来源"
            Secondary("$progress · 已等待 $elapsed 秒")
        }
        if (elapsed >= 20) {
            Secondary(torrentWaitingDiagnosis(candidates, connected, stats?.usingProxy == true))
        }
        FlowRow(horizontalArrangement = Arrangement.spacedBy(4.dp)) {
            FilledTonalButton(onClick = { model.torrentAction(task.id, "retry_metadata") }, enabled = !pending) {
                Text("重试")
            }
            if (blocked != null || elapsed >= 20) TextButton(onClick = model::openTorrentSettings) {
                Text("磁力设置")
            }
            TextButton(onClick = { model.torrentAction(task.id, "cancel") }, enabled = !pending) {
                Text("取消任务")
            }
        }
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun TorrentSelection(model: WorkshopViewModel, task: TorrentTask, settings: Map<String, String>, pending: Boolean) {
    var loadEpoch by remember { mutableIntStateOf(0) }
    var files by remember { mutableStateOf<List<TorrentFileEntry>?>(null) }
    var loadFailed by remember { mutableStateOf(false) }
    var selectedIndices by rememberSaveable { mutableStateOf<IntArray?>(null) }
    var search by rememberSaveable { mutableStateOf("") }
    var extension by rememberSaveable { mutableStateOf("") }
    var pathId by rememberSaveable { mutableStateOf(defaultDownloadPaths.first().id) }
    var sequential by rememberSaveable { mutableStateOf(task.sequential) }
    LaunchedEffect(task.id, loadEpoch) {
        loadFailed = false
        val entries = model.loadTorrentFiles(task.id)?.filterNot { it.isPad }
        if (entries == null) loadFailed = true else {
            if (selectedIndices == null) selectedIndices = entries.filter { it.sizeBytes > 0 }.map { it.fileIndex }.toIntArray()
            files = entries
        }
    }
    val context = LocalContext.current
    val paths by produceState(defaultDownloadPaths, settings["savedPathsJson"], context) {
        value = withContext(Dispatchers.IO) {
            val granted = runCatching {
                context.contentResolver.persistedUriPermissions.filter { it.isReadPermission && it.isWritePermission }
                    .map { it.uri }.toSet()
            }.getOrDefault(emptySet())
            defaultDownloadPaths + savedDownloadPaths(settings).filter {
                it.id != "default" && it.path.startsWith("content://") && Uri.parse(it.path) in granted
            }
        }
    }
    val freeBytes by produceState<Long?>(null, context, task.id) {
        value = withContext(Dispatchers.IO) {
            runCatching { StatFs(context.filesDir.absolutePath).availableBytes }.getOrNull()
        }
    }
    val path = paths.firstOrNull { it.id == pathId } ?: paths.first()
    val selected = remember(selectedIndices) { selectedIndices?.toSet().orEmpty() }
    val visible = remember(files, search, extension) { filterTorrentFiles(files.orEmpty(), search, extension) }
    val (count, size) = remember(files, selected) { torrentSelectionSummary(files.orEmpty(), selected) }
    val destination = if (path.id == "default") null else DownloadDestination(path.path, "", path.display)
    val confirm = {
        model.confirmTorrentSelection(task.id, selected, destination, sequential)
    }
    Column(Modifier.fillMaxWidth()) {
        LazyColumn(Modifier.fillMaxWidth().weight(1f, fill = false),
            contentPadding = PaddingValues(horizontal = 16.dp, vertical = 8.dp),
            verticalArrangement = Arrangement.spacedBy(4.dp)) {
            item {
                Text(task.title, style = MaterialTheme.typography.titleMedium, maxLines = 2, overflow = TextOverflow.Ellipsis)
                when {
                    loadFailed -> {
                        Problem("暂时无法读取文件清单。")
                        TextButton(onClick = { loadEpoch++ }) { Text("重新读取") }
                    }
                    files == null -> Secondary("正在读取文件清单…")
                    files?.isEmpty() == true -> Secondary("这条资源没有可下载的文件。")
                }
            }
            if (!files.isNullOrEmpty()) {
                item {
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                        Box(Modifier.weight(1f)) {
                            ChoiceField("保存位置", paths.map { it.id to it.name }, path.id, { pathId = it ?: pathId }, !pending)
                        }
                        Column(Modifier.weight(1f)) {
                            Text(path.display, style = MaterialTheme.typography.bodySmall,
                                maxLines = 1, overflow = TextOverflow.Ellipsis)
                            Secondary(freeBytes?.let { "手机可用 ${formatBytes(it)}" } ?: "无法读取可用空间")
                        }
                    }
                    if (freeBytes?.let { size > it } == true) Problem("所选文件超过手机当前可用空间。")
                }
                item {
                    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        OutlinedTextField(search, { search = it }, Modifier.weight(2f),
                            label = { Text("搜索文件名", maxLines = 1) }, singleLine = true, enabled = !pending)
                        OutlinedTextField(extension, { extension = it }, Modifier.weight(1f),
                            label = { Text("后缀") }, placeholder = { Text("如 mp4", maxLines = 1) },
                            singleLine = true, enabled = !pending)
                    }
                    val filtering = search.isNotBlank() || extension.isNotBlank()
                    FlowRow(horizontalArrangement = Arrangement.spacedBy(4.dp),
                        itemVerticalAlignment = Alignment.CenterVertically) {
                        Row(Modifier.heightIn(min = 48.dp)
                            .toggleable(sequential, enabled = !pending, role = Role.Checkbox) { sequential = it },
                            verticalAlignment = Alignment.CenterVertically) {
                            Checkbox(sequential, onCheckedChange = null, enabled = !pending)
                            Text("按顺序优先下载", Modifier.padding(start = 8.dp))
                        }
                        TextButton(onClick = {
                            selectedIndices = updateTorrentSelection(selected, visible, true).toIntArray()
                        }, enabled = !pending && visible.any { it.fileIndex !in selected }) {
                            Text(if (filtering) "全选结果" else "全选")
                        }
                        TextButton(onClick = {
                            selectedIndices = updateTorrentSelection(selected, visible, false).toIntArray()
                        }, enabled = !pending && visible.any { it.fileIndex in selected }) {
                            Text(if (filtering) "取消全选结果" else "取消全选")
                        }
                    }
                    if (visible.isEmpty()) Secondary("没有符合筛选条件的文件。")
                }
                items(visible, key = { it.fileIndex }) { file ->
                    val checked = file.fileIndex in selected
                    Row(Modifier.fillMaxWidth().heightIn(min = 48.dp)
                        .toggleable(checked, enabled = !pending, role = Role.Checkbox) { choose ->
                            selectedIndices = (if (choose) selected + file.fileIndex else selected - file.fileIndex).toIntArray()
                        }, horizontalArrangement = Arrangement.spacedBy(12.dp), verticalAlignment = Alignment.CenterVertically) {
                        Checkbox(checked, onCheckedChange = null, enabled = !pending)
                        Column(Modifier.weight(1f)) {
                            Text(file.relPath, style = MaterialTheme.typography.bodyMedium,
                                maxLines = 4, overflow = TextOverflow.Ellipsis)
                            Secondary(formatBytes(file.sizeBytes))
                        }
                    }
                }
            }
        }
        if (!files.isNullOrEmpty()) {
            HorizontalDivider()
            TorrentSelectionFooter(count, size, pending, confirm)
        }
    }
}

@Composable
private fun TorrentSelectionFooter(count: Int, size: Long, pending: Boolean, confirm: () -> Unit) {
    Row(Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 4.dp),
        horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
        Text("已选 $count 个文件 · 共 ${formatBytes(size)}", Modifier.weight(1f), style = MaterialTheme.typography.bodyMedium)
        Button(onClick = confirm, enabled = size > 0 && !pending) { Text(if (pending) "正在准备…" else "开始下载") }
    }
}
