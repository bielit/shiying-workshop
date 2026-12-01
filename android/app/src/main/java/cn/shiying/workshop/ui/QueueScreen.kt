package cn.shiying.workshop.ui

import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import cn.shiying.workshop.Diagnostic
import cn.shiying.workshop.ACTIVE_LOCAL_JOB_STATES
import cn.shiying.workshop.FINISHED_JOB_STATES
import cn.shiying.workshop.WorkshopViewModel
import cn.shiying.workshop.data.LocalJob
import cn.shiying.workshop.number
import cn.shiying.workshop.stateLabel
import cn.shiying.workshop.text
import org.json.JSONObject
import java.util.Locale

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun QueueScreen(model: WorkshopViewModel, jobs: List<LocalJob>, paired: Boolean,
    localAction: (LocalJob, String) -> Unit, modifier: Modifier = Modifier) {
    val batches = jobs.groupBy { it.batch }
    var removingId by rememberSaveable { mutableStateOf<String?>(null) }
    var confirmClear by rememberSaveable { mutableStateOf(false) }
    val removing = jobs.firstOrNull { it.id == removingId }
    if (removing != null || confirmClear) AlertDialog(
        onDismissRequest = { removingId = null; confirmClear = false },
        title = { Text(if (confirmClear) "清理已结束任务" else "停止并删除任务") },
        text = { Text(if (confirmClear)
            "将移除已完成、已取消和失败的任务记录。已保存的文件和暂停的任务会保留。"
            else "该任务正在进行中，确定停止并从队列移除吗？已保存的文件不会被删除。") },
        confirmButton = {
            TextButton(onClick = {
                if (confirmClear) model.clearFinishedJobs() else removing?.let { localAction(it, "delete") }
                removingId = null
                confirmClear = false
            }, enabled = !model.busy) { Text(if (confirmClear) "清理" else "停止并删除") }
        },
        dismissButton = { TextButton(onClick = { removingId = null; confirmClear = false }) { Text("返回") } }
    )
    LazyColumn(modifier, contentPadding = PaddingValues(16.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
        item {
            Text("手机任务", style = MaterialTheme.typography.titleLarge)
            FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                OutlinedButton(onClick = { confirmClear = true },
                    enabled = !model.busy && jobs.any { it.state in FINISHED_JOB_STATES }) { Text("清理已结束") }
                if (jobs.any { it.state == "queued" } && jobs.none { it.state in ACTIVE_LOCAL_JOB_STATES }) {
                    FilledTonalButton(onClick = { model.startQueue = true }) { Text("开始处理") }
                }
            }
            if (jobs.isEmpty()) Secondary("还没有手机任务。解析链接或选择本机文件后，就能在这里看进度。")
            else Secondary("删除任务会保留已保存的文件。")
        }
        for ((batch, list) in batches) {
            if (list.size > 1) item("batch:$batch") {
                val completed = list.count { it.state == "completed" }
                Secondary("本批已完成 $completed / " + list.size + " 项")
            }
            items(list, key = { it.id }) { job ->
                TaskCard(job.title, job.state, job.stage, job.details, model.app.errorLabel(job.details.text("code")),
                    actions(job.state) + ("delete" to "删除"), { action ->
                        if (action == "delete" && job.state in ACTIVE_LOCAL_JOB_STATES) removingId = job.id
                        else localAction(job, action)
                    }, !model.busy)
            }
        }
        item {
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                Text("电脑任务", style = MaterialTheme.typography.titleLarge)
                if (paired) TextButton(onClick = model::refreshComputer) { Text("刷新") }
            }
            if (!paired) Secondary("在设置里连接电脑后，可以在手机上查看电脑任务。")
            else if (model.remoteJobs.isEmpty() && model.pending.isEmpty() && model.remoteIssue == null)
                Secondary("还没有交给这台电脑的任务。")
            model.remoteIssue?.let { Problem(it) }
        }
        items(model.pending, key = { "pending:$it" }) { id ->
            SectionCard {
                Text("等待确认的电脑任务", style = MaterialTheme.typography.titleMedium)
                Secondary("电脑还没确认收到。重试会沿用原来的提交编号。")
                TextButton(onClick = { model.retrySubmission(id) }, enabled = !model.busy) { Text("重新提交") }
            }
        }
        items(model.remoteJobs, key = { "remote:" + it.id }) { job ->
            TaskCard(job.title, job.state, job.data.text("stage").orEmpty(), job.data,
                model.app.errorLabel(job.data.text("errorCode")), actions(job.state, remote = true),
                { model.remoteAction(job, it) }, !model.busy)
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
        Secondary(current + (percent?.let { " · $it%" } ?: ""))
        if (percent != null) LinearProgressIndicator(progress = { percent / 100f }, Modifier.fillMaxWidth())
        else if (state in progressing) LinearProgressIndicator(Modifier.fillMaxWidth())
        val size = data.number("receivedBytes")?.let { received ->
            formatBytes(received) + (data.number("totalBytes")?.let { " / " + formatBytes(it) } ?: "")
        }
        val throughput = data.number("bytesPerSecond")?.let { formatBytes(it) + "/秒" }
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

internal fun formatBytes(bytes: Long): String = when {
    bytes < 1024 -> "$bytes 字节"
    bytes < 1024 * 1024 -> String.format(Locale.ROOT, "%.1f KB", bytes / 1024.0)
    bytes < 1024L * 1024 * 1024 -> String.format(Locale.ROOT, "%.1f MB", bytes / (1024.0 * 1024))
    else -> String.format(Locale.ROOT, "%.1f GB", bytes / (1024.0 * 1024 * 1024))
}
