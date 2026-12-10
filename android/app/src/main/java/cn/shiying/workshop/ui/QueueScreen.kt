package cn.shiying.workshop.ui

import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import cn.shiying.workshop.Diagnostic
import cn.shiying.workshop.QueueSection
import cn.shiying.workshop.matchesSearch
import cn.shiying.workshop.visibleLink
import cn.shiying.workshop.data.LocalAsset
import cn.shiying.workshop.ACTIVE_LOCAL_JOB_STATES
import cn.shiying.workshop.FINISHED_JOB_STATES
import cn.shiying.workshop.WorkshopViewModel
import cn.shiying.workshop.data.LocalJob
import cn.shiying.workshop.number
import cn.shiying.workshop.stateLabel
import cn.shiying.workshop.text
import cn.shiying.workshop.torrent.TorrentLiveStats
import cn.shiying.workshop.torrent.TorrentTask
import org.json.JSONObject
import java.util.Locale
import java.util.Date
import java.text.DateFormat
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun QueueScreen(model: WorkshopViewModel, jobs: List<LocalJob>, assets: List<LocalAsset>, paired: Boolean,
    localAction: (LocalJob, String) -> Unit, modifier: Modifier = Modifier) {
    val section = model.queueSection
    val records by model.history.collectAsState()
    val torrents by model.torrentTasks.collectAsState()
    var search by rememberSaveable { mutableStateOf("") }
    val downloads = section == QueueSection.Downloads
    val jobSection = jobs.filter { QueueSection.forKind(it.kind) == section }
    val parsed = if (section == QueueSection.Parses) records else emptyList()
    val jobIds = jobSection.filter { it.kind in setOf("url", "file") }.map { it.id }
    val parseIds = parsed.map { it.id }
    val links by produceState<Map<String, String>>(emptyMap(), jobIds, parseIds, search.isBlank()) {
        value = if (search.isBlank()) emptyMap() else withContext(Dispatchers.IO) {
            buildMap {
                jobIds.forEach { id -> model.app.repo.jobLink(id)?.let { put(id, it) } }
                parsed.forEach { put(it.id, model.app.repo.parseLink(it)) }
            }
        }
    }
    val byOwner = assets.associateBy { it.owner }
    val visibleJobs = jobSection.filter { job ->
        val asset = byOwner[job.options.text("owner") ?: job.id]
        matchesSearch(search, job.title, job.options.text("filename"), asset?.name, links[job.id], asset?.sourceUrl)
    }
    val visibleRecords = parsed.filter { matchesSearch(search, it.title, it.sourceUrl, links[it.id]) }
    val downloadRemote = model.remoteJobs.filter { QueueSection.forKind(it.data.optString("kind")) == QueueSection.Downloads }
    val parseRemote = model.remoteJobs - downloadRemote.toSet()
    val sectionRemote = if (downloads) downloadRemote else parseRemote
    val visibleRemote = sectionRemote.filter {
        matchesSearch(search, it.title, it.data.text("filename"), it.data.text("url"), it.data.text("sourceUrl"))
    }
    val batches = visibleJobs.groupBy { it.batch }
    val formatter = remember { DateFormat.getDateTimeInstance(DateFormat.SHORT, DateFormat.SHORT) }
    var removingId by rememberSaveable { mutableStateOf<String?>(null) }
    var confirmClear by rememberSaveable { mutableStateOf<QueueSection?>(null) }
    val removing = jobs.firstOrNull { it.id == removingId }
    val clearing = confirmClear
    if (removing != null || clearing != null) AlertDialog(
        onDismissRequest = { removingId = null; confirmClear = null },
        title = { Text(if (clearing != null) "清理${clearing.label}" else "停止并删除任务") },
        text = { Text(if (clearing != null)
            "移除这个分区的已结束记录。已保存文件和未结束的任务会保留。"
            else "确定停止并移除这个任务？已保存文件会保留。") },
        confirmButton = {
            TextButton(onClick = {
                if (clearing != null) model.clearFinishedJobs(clearing) else removing?.let { localAction(it, "delete") }
                removingId = null
                confirmClear = null
            }, enabled = !model.busy) { Text(if (clearing != null) "清理" else "停止并删除") }
        },
        dismissButton = { TextButton(onClick = { removingId = null; confirmClear = null }) { Text("取消") } }
    )
    Column(modifier) {
        TabRow(selectedTabIndex = section.ordinal, containerColor = MaterialTheme.colorScheme.background) {
            for (tab in QueueSection.entries) {
                val count = when (tab) {
                    QueueSection.Downloads -> jobs.count { QueueSection.forKind(it.kind) == tab } +
                        downloadRemote.size + model.pending.size
                    QueueSection.Parses -> jobs.count { QueueSection.forKind(it.kind) == tab } + records.size + parseRemote.size
                    QueueSection.Torrents -> torrents.count { task -> task.userIntent == "run" &&
                        (task.contentState in setOf("metadata", "awaiting_selection", "queued", "downloading", "publishing") ||
                            task.contentState == "published" && task.shareState == "seeding") }
                }
                Tab(section == tab, onClick = { model.queueSection = tab }, text = {
                    if (tab == QueueSection.Torrents) {
                        Row(horizontalArrangement = Arrangement.spacedBy(6.dp), verticalAlignment = Alignment.CenterVertically) {
                            Text(tab.label)
                            Badge { Text(count.toString()) }
                        }
                    } else Text("${tab.label}（$count）")
                })
            }
        }
        OutlinedTextField(search, { search = it }, modifier = Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 8.dp),
            label = { Text("搜索当前分区") }, placeholder = { Text("标题、文件名或链接") }, singleLine = true,
            trailingIcon = if (search.isNotEmpty()) {{ TextButton(onClick = { search = "" }) { Text("清空") } }} else null)
        if (section == QueueSection.Torrents) TorrentQueue(model, torrents, search)
        else key(section) {
            LazyColumn(Modifier.fillMaxSize(), contentPadding = PaddingValues(horizontal = 16.dp, vertical = 8.dp),
                verticalArrangement = Arrangement.spacedBy(12.dp)) {
                item {
                    FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        OutlinedButton(onClick = { confirmClear = section },
                            enabled = !model.busy && (parsed.isNotEmpty() || jobSection.any { it.state in FINISHED_JOB_STATES })) {
                            Text("清理已结束")
                        }
                        if (downloads && jobs.any { it.state == "queued" } && jobs.none { it.state in ACTIVE_LOCAL_JOB_STATES }) {
                            FilledTonalButton(onClick = { model.startQueue = true }) { Text("开始处理") }
                        }
                    }
                    if (visibleJobs.isEmpty() && visibleRecords.isEmpty() && visibleRemote.isEmpty() &&
                        (!downloads || model.pending.isEmpty() || search.isNotBlank())) {
                        Secondary(when {
                            search.isNotBlank() -> "没有找到匹配的记录。"
                            downloads -> "还没有下载或转换任务。"
                            else -> "解析网页或检查直链后，记录会显示在这里。"
                        })
                    }
                }
                items(visibleRecords, key = { "parse:${it.id}" }) { record ->
                    SectionCard {
                        Text(record.title, style = MaterialTheme.typography.titleMedium)
                        val category = if (record.kind == "probe_file") "直链探测" else "网页解析"
                        val date = formatter.format(Date(record.createdAt))
                        Secondary("$category · ${visibleLink(record.sourceUrl)} · $date")
                        if (record.state == "failed") {
                            StatusBadge("解析失败", BadgeTone.Problem)
                            record.details.text("message")?.let { Problem(it) }
                            record.details.optJSONObject("debug")?.let { DiagnosticButton(Diagnostic.fromJson(it)) }
                        } else {
                            StatusBadge(if (record.kind == "probe_url") "已解析 ${record.count} 项" else "已探测", BadgeTone.Positive)
                        }
                        FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                            TextButton(onClick = { model.reopenParse(record) }, enabled = !model.busy) {
                                Text(if (record.state == "failed") "重试" else if (record.kind == "probe_file") "重新检查" else "查看解析")
                            }
                            TextButton(onClick = { model.removeParse(record.id) }, enabled = !model.busy) { Text("移除") }
                        }
                    }
                }
                for ((batch, list) in batches) {
                    if (list.size > 1) item("batch:$batch") {
                        val completed = list.count { it.state == "completed" }
                        Secondary("本批已完成 $completed / ${list.size} 项")
                    }
                    items(list, key = { it.id }) { job ->
                        val saved = job.state == "completed" && byOwner.containsKey(job.options.text("owner") ?: job.id)
                        val options = actions(job.state) + (if (saved) listOf("library" to "去成品库查看") else emptyList()) +
                            ("delete" to "删除")
                        TaskCard(job.title, job.state, job.stage, job.details, model.app.errorLabel(job.details.text("code")),
                            options, { action ->
                                when {
                                    action == "library" -> model.showSavedAsset(job)
                                    action == "delete" && job.state in ACTIVE_LOCAL_JOB_STATES -> removingId = job.id
                                    else -> localAction(job, action)
                                }
                            }, !model.busy)
                    }
                }
                if (downloads && (search.isBlank() || visibleRemote.isNotEmpty())) item {
                    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                        Text("电脑任务", style = MaterialTheme.typography.titleLarge)
                        if (paired) TextButton(onClick = model::refreshComputer) { Text("刷新") }
                    }
                    if (!paired) Secondary("配对后可以在手机上查看电脑任务。")
                    else if (sectionRemote.isEmpty() && model.pending.isEmpty() && model.remoteIssue == null)
                        Secondary("还没有交给这台电脑的任务。")
                    model.remoteIssue?.let { Problem(it) }
                }
                if (downloads && search.isBlank()) items(model.pending, key = { "pending:$it" }) { id ->
                    SectionCard {
                        Text("等待确认的电脑任务", style = MaterialTheme.typography.titleMedium)
                        Secondary("电脑还没确认收到。重试会沿用原来的提交编号。")
                        TextButton(onClick = { model.retrySubmission(id) }, enabled = !model.busy) { Text("重新提交") }
                    }
                }
                items(visibleRemote, key = { "remote:" + it.id }) { job ->
                    TaskCard(job.title, job.state, job.data.text("stage").orEmpty(), job.data,
                        model.app.errorLabel(job.data.text("errorCode")), actions(job.state, remote = true),
                        { model.remoteAction(job, it) }, !model.busy)
                }
            }
        }
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun TaskCard(title: String, state: String, stage: String, data: JSONObject, error: String?,
    options: List<Pair<String, String>>, action: (String) -> Unit, enabled: Boolean) {
    SectionCard {
        Text(title, style = MaterialTheme.typography.titleMedium, maxLines = 3,
            overflow = androidx.compose.ui.text.style.TextOverflow.Ellipsis)
        val current = if (state == "running" && stage.isNotBlank()) stateLabel(stage) else stateLabel(state)
        val percent = data.number("percent")?.coerceIn(0, if (state == "completed") 100 else 99)
        val tone = when (state) {
            "completed" -> BadgeTone.Positive
            "failed", "needs_attention" -> BadgeTone.Problem
            "paused", "retry_wait" -> BadgeTone.Attention
            else -> BadgeTone.Neutral
        }
        StatusBadge(current + (percent?.let { " · $it%" } ?: ""), tone)
        if (percent != null) LinearProgressIndicator(progress = { percent / 100f }, Modifier.fillMaxWidth())
        else if (state in progressing) LinearProgressIndicator(Modifier.fillMaxWidth())
        val size = data.number("receivedBytes")?.let { received ->
            formatBytes(received) + (data.number("totalBytes")?.let { " / " + formatBytes(it) } ?: "")
        }
        val throughput = data.number("bytesPerSecond")?.let { formatRate(it) }
        val processed = data.number("processedMs")?.let { "已处理 " + formatDuration(it) }
        val threads = data.number("threads")?.let { "$it 个活跃线程" }
        val eta = data.number("etaSeconds")?.let { "剩余 " + formatDuration(it * 1000) }
        val detail = listOfNotNull(size, throughput, threads, eta, processed).joinToString(" · ")
        if (detail.isNotEmpty()) Secondary(detail)
        val reported = data.text("strategy")
        val strategy = when (reported) {
            "remux", "copy" -> "极速封装"
            "audio_only", "audio", "audio_encode" -> "转换音轨"
            "transcode", "reencode", "video_encode" -> "重新编码"
            "gif" -> "生成动图"
            else -> reported
        }
        val reason = data.text("reason")
        listOfNotNull(strategy, reason).joinToString(" · ").takeIf { it.isNotEmpty() }?.let { Secondary(it) }
        val code = data.text("code") ?: data.text("errorCode")
        val explanation = if (code == "FORMAT_CHANGED") "原链接的画质、音轨或视频已变更，请重新解析后选择。"
            else data.text("message") ?: error
        if (explanation != null) {
            if (state == "failed" || state == "needs_attention") Problem(explanation) else Secondary(explanation)
        } else if (state == "failed") Problem("处理失败，可以重试。")
        if (state == "failed") {
            data.optJSONObject("debug")?.let { DiagnosticButton(Diagnostic.fromJson(it)) }
        }
        FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            options.forEach { (value, label) ->
                TextButton(onClick = { action(value) }, enabled = enabled) { Text(label) }
            }
        }
    }
}

private val progressing = setOf("running", "extracting", "probing", "downloading", "converting", "publishing")
private fun actions(state: String, remote: Boolean = false): List<Pair<String, String>> = when (state) {
    "paused" -> listOf("resume" to "继续", "cancel" to "取消")
    "failed", "cancelled", "retry_wait" -> listOf("retry" to "重试")
    "pausing" -> listOf("cancel" to "取消")
    "queued", "running", "extracting", "probing", "downloading", "converting", "waiting_convert" ->
        listOf("pause" to "暂停", "cancel" to "取消")
    "needs_attention" -> if (remote) listOf("cancel" to "取消") else listOf("retry" to "重试")
    else -> emptyList()
}

@Composable
private fun TorrentQueue(model: WorkshopViewModel, tasks: List<TorrentTask>, search: String) {
    val stats by model.torrentStats.collectAsState()
    val collections by model.torrentCollections.collectAsState()
    val byTask = remember(collections) { collections.associateBy { it.taskId } }
    val visible = remember(tasks, search) { tasks.filter { matchesSearch(search, it.title) } }
    LazyColumn(Modifier.fillMaxSize(), contentPadding = PaddingValues(horizontal = 16.dp, vertical = 8.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp)) {
        if (visible.isEmpty()) item {
            Secondary(if (search.isBlank()) "可在首页粘贴磁力链接或导入种子文件。" else "没有找到匹配的磁力任务。")
        }
        items(visible, key = { it.id }) { task ->
            TorrentTaskCard(task, stats[task.id], byTask[task.id]?.id, model)
        }
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
internal fun TorrentTaskCard(task: TorrentTask, stats: TorrentLiveStats?, collectionId: String?,
    model: WorkshopViewModel, showDetails: Boolean = true) {
    val paused = task.userIntent == "pause"
    val seeding = task.contentState == "published" && task.shareState == "seeding"
    val canPause = seeding || task.contentState in setOf("metadata", "queued", "downloading", "publishing")
    val ended = task.contentState in setOf("cancelled", "failed") || task.contentState == "published" && !seeding
    val (label, tone) = when {
        task.contentState == "cancelled" -> "已取消" to BadgeTone.Neutral
        task.contentState == "failed" -> "失败" to BadgeTone.Problem
        paused -> "已暂停" to BadgeTone.Attention
        stats?.wifiPaused == true -> "仅 Wi-Fi 暂停" to BadgeTone.Attention
        seeding -> "做种中" to BadgeTone.Positive
        else -> when (task.contentState) {
            "metadata" -> "获取清单" to BadgeTone.Neutral
            "awaiting_selection" -> "待选文件" to BadgeTone.Attention
            "downloading" -> "下载中" to BadgeTone.Positive
            "publishing" -> "保存中" to BadgeTone.Positive
            "published" -> "已完成" to BadgeTone.Positive
            else -> "等待中" to BadgeTone.Neutral
        }
    }
    val enabled = !model.torrentCommandPending(task.id)
    var confirmDelete by rememberSaveable(task.id) { mutableStateOf(false) }
    SectionCard {
        Text(task.title, style = MaterialTheme.typography.titleMedium)
        StatusBadge(label, tone)
        val total = task.selectedBytes
        if (total > 0) {
            val done = maxOf(task.downloadedBytes, stats?.wantedDone ?: 0).coerceIn(0, total)
            LinearProgressIndicator(progress = { (done.toDouble() / total).toFloat() }, Modifier.fillMaxWidth())
            Secondary("已下载 ${formatBytes(done)} / ${formatBytes(total)}")
        }
        if (stats != null && !stats.wifiPaused) {
            Secondary("下载 ${formatRate(stats.downloadRate.toLong())} · 上传 ${formatRate(stats.uploadRate.toLong())} · ${stats.numPeers} 个节点")
        }
        if (seeding) {
            val ratio = if (total > 0) String.format(Locale.getDefault(), "%.2f", task.uploadedBytes.toDouble() / total) else "—"
            val duration = formatDuration((task.seedingSeconds * 1000).toLong())
            val remaining = if (task.policy.seedMode == "moderate") {
                val millis = (task.policy.seedMinutes * 60_000L - (task.seedingSeconds * 1000).toLong()).coerceAtLeast(0)
                "最多剩余 ${formatDuration(millis)}"
            } else "时长不限"
            Text("已上传 ${formatBytes(task.uploadedBytes)} · 当前分享比 $ratio")
            Secondary("已做种 $duration · $remaining")
        }
        task.errorMessage?.let { Problem(it) }
        FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            if (showDetails && task.contentState == "awaiting_selection") {
                FilledTonalButton(onClick = { model.openTorrentSheet(task.id) }, enabled = enabled) { Text("选择文件") }
            } else if (showDetails && !ended && task.contentState != "published") {
                TextButton(onClick = { model.openTorrentSheet(task.id) }, enabled = enabled) { Text("查看进度") }
            }
            if (seeding) FilledTonalButton(onClick = { model.torrentAction(task.id, "stop_seed") }, enabled = enabled) {
                Text("停止做种")
            }
            if (canPause) {
                TextButton(onClick = { model.torrentAction(task.id, if (paused) "resume" else "pause") }, enabled = enabled) {
                    Text(if (paused) "继续" else "暂停")
                }
            }
            if (task.contentState == "failed") {
                val retry = when {
                    task.canRetryTorrentMetadata() -> "retry_metadata"
                    task.errorCode == "publish" && task.policy.verified -> "retry_publish"
                    task.errorCode == "download" && task.policy.manifest -> "resume"
                    else -> null
                }
                if (retry != null) TextButton(onClick = {
                    if (retry == "retry_metadata" && showDetails) model.openTorrentSheet(task.id)
                    model.torrentAction(task.id, retry)
                }, enabled = enabled) { Text("重试") }
            }
            if (collectionId != null) TextButton(onClick = { model.openTorrentCollection(collectionId) }) { Text("查看成品") }
            if (!ended && !seeding) TextButton(onClick = { model.torrentAction(task.id, "cancel") }, enabled = enabled) {
                Text("取消")
            }
            if (ended) TextButton(onClick = { confirmDelete = true }, enabled = enabled) { Text("删除记录") }
        }
    }
    if (confirmDelete) AlertDialog(
        onDismissRequest = { confirmDelete = false },
        title = { Text("删除磁力任务记录？") },
        text = { Text("已保存的成品会保留，可继续在成品库查看。") },
        confirmButton = {
            TextButton(onClick = {
                confirmDelete = false
                model.torrentAction(task.id, "delete")
            }, enabled = enabled) { Text("删除记录") }
        },
        dismissButton = { TextButton(onClick = { confirmDelete = false }) { Text("返回") } },
    )
}

internal fun formatBytes(bytes: Long): String = when {
    bytes < 1024 -> "$bytes B"
    bytes < 1024 * 1024 -> String.format(Locale.ROOT, "%.1f KB", bytes / 1024.0)
    bytes < 1024L * 1024 * 1024 -> String.format(Locale.ROOT, "%.1f MB", bytes / (1024.0 * 1024))
    else -> String.format(Locale.ROOT, "%.1f GB", bytes / (1024.0 * 1024 * 1024))
}

private fun formatRate(bytes: Long): String = if (bytes >= 1024L * 1024)
    String.format(Locale.ROOT, "%.1f MB/s", bytes / (1024.0 * 1024))
    else String.format(Locale.ROOT, "%.1f KB/s", bytes / 1024.0)
