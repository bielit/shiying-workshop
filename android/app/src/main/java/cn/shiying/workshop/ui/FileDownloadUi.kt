package cn.shiying.workshop.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Delete
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.AssistChip
import androidx.compose.material3.Button
import androidx.compose.material3.FilledTonalButton
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import cn.shiying.workshop.FilePreview
import cn.shiying.workshop.SavedDownloadPath
import cn.shiying.workshop.SuffixRule
import cn.shiying.workshop.WorkshopViewModel
import cn.shiying.workshop.defaultSuffixRules
import cn.shiying.workshop.downloadRetries
import cn.shiying.workshop.downloadThreads
import cn.shiying.workshop.folderSegments
import cn.shiying.workshop.newId
import cn.shiying.workshop.publicDownloadPath
import cn.shiying.workshop.resolveFileDestination
import cn.shiying.workshop.savedDownloadPaths
import cn.shiying.workshop.suffixRules
import org.json.JSONArray

private fun formatFileBytes(bytes: Long?): String {
    if (bytes == null || bytes < 0L) return "大小未知"
    val units = arrayOf("B", "KB", "MB", "GB")
    var value = bytes.toDouble()
    var index = 0
    while (value >= 1024.0 && index < units.lastIndex) {
        value /= 1024.0
        index++
    }
    return if (index == 0) "$bytes B" else "%.1f %s".format(value, units[index])
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun FileDownloadCard(model: WorkshopViewModel, preview: FilePreview, settings: Map<String, String>) {
    val paths = remember(settings["savedPathsJson"]) { savedDownloadPaths(settings) }
    val defaultThreads = remember(settings["downloadThreads"]) { downloadThreads(settings) }
    var overrideId by remember(preview.url) { mutableStateOf("") }
    var threads by remember(preview.url, defaultThreads) { mutableStateOf(if (preview.parallel) defaultThreads else 1) }

    val destination = remember(preview.filename, settings, overrideId) {
        runCatching {
            resolveFileDestination(preview.filename, settings, overrideId.takeIf { it.isNotBlank() })
        }.getOrNull()
    }

    SectionCard {
        Text("直链高速下载", style = MaterialTheme.typography.titleMedium)
        Text(preview.filename, style = MaterialTheme.typography.titleSmall, maxLines = 2, overflow = TextOverflow.Ellipsis)
        FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            AssistChip(onClick = {}, enabled = false, label = { Text(formatFileBytes(preview.size)) })
            AssistChip(
                onClick = {},
                enabled = false,
                label = { Text(if (preview.parallel) "支持多线程提速" else "单线程兼容下载") }
            )
            destination?.rule?.takeIf { overrideId.isBlank() }?.let {
                AssistChip(onClick = {}, enabled = false, label = { Text("自动归类：$it") })
            }
        }
        if (destination != null) {
            Secondary("预计保存到：${destination.display}")
        }
        val pathOptions = listOf("" to "按后缀自动归类（默认）") + paths.map { it.id to "${it.name}（${it.display}）" }
        ChoiceField(
            label = "保存位置",
            options = pathOptions,
            selected = overrideId,
            onSelect = { overrideId = it.orEmpty() },
            enabled = !model.busy
        )
        if (preview.parallel) {
            val threadOptions = (1..8).map { it.toString() to "$it 线程并发" }
            ChoiceField(
                label = "下载线程",
                options = threadOptions,
                selected = threads.toString(),
                onSelect = { threads = it?.toIntOrNull()?.coerceIn(1, 8) ?: defaultThreads },
                enabled = !model.busy
            )
        }
        FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            Button(
                onClick = { model.downloadFile(preview, threads, overrideId.takeIf { it.isNotBlank() }) },
                enabled = !model.busy
            ) { Text(if (preview.parallel) "多线程高速下载" else "开始下载") }
            TextButton(onClick = model::closeFilePreview, enabled = !model.busy) { Text("取消") }
        }
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun FileDownloadSettings(
    model: WorkshopViewModel,
    settings: Map<String, String>,
    pickFolder: () -> Unit
) {
    val paths = remember(settings["savedPathsJson"]) { savedDownloadPaths(settings) }
    val rules = remember(settings["suffixRulesJson"]) { suffixRules(settings) }
    val defaultPathId = settings["savedPathId"]?.takeIf { id -> paths.any { it.id == id } } ?: paths.first().id
    val threads = downloadThreads(settings)
    val retries = downloadRetries(settings)
    val clipboardOn = settings["clipboardDetect"] != "false"
    val autoSortOn = settings["autoSortBySuffix"] != "false"

    var showAddPublicPath by remember { mutableStateOf(false) }
    var newPathName by remember { mutableStateOf("") }
    var newPathDir by remember { mutableStateOf("") }
    var pathError by remember { mutableStateOf<String?>(null) }

    var editingRule by remember { mutableStateOf<SuffixRule?>(null) }
    var creatingRule by remember { mutableStateOf(false) }
    var ruleName by remember { mutableStateOf("") }
    var ruleExts by remember { mutableStateOf("") }
    var ruleTargetId by remember { mutableStateOf("") }
    var ruleSubfolder by remember { mutableStateOf("") }
    var ruleError by remember { mutableStateOf<String?>(null) }

    fun savePaths(next: List<SavedDownloadPath>, nextDefaultId: String = defaultPathId) {
        val arr = JSONArray().apply { next.forEach { put(it.toJson()) } }
        val resolvedDefault = if (next.any { it.id == nextDefaultId }) nextDefaultId else next.first().id
        model.fileSettings("savedPathsJson" to arr.toString(), "savedPathId" to resolvedDefault)
    }

    fun saveRules(next: List<SuffixRule>) {
        val arr = JSONArray().apply { next.forEach { put(it.toJson()) } }
        model.fileSettings("suffixRulesJson" to arr.toString())
    }

    LaunchedEffect(model.treePick) {
        val picked = model.treePick ?: return@LaunchedEffect
        model.treePick = null
        val updated = paths.filterNot { it.path == picked.path } + picked
        savePaths(updated)
        model.message = "已添加常用目录：${picked.name}"
    }

    SectionCard {
        Text("高速下载引擎", style = MaterialTheme.typography.titleMedium)
        Secondary("支持多线程切块提速、出错自动重试、按后缀自动归类和常用保存目录快速切换。")

        ChoiceField(
            label = "默认并发线程数",
            options = (1..8).map { it.toString() to "$it 线程" },
            selected = threads.toString(),
            onSelect = { model.fileSettings("downloadThreads" to (it ?: threads.toString())) },
            enabled = !model.busy
        )
        ChoiceField(
            label = "出错自动重试次数",
            options = listOf(0, 1, 2, 3, 5, 8, 10).map { it.toString() to "最多重试 $it 次" },
            selected = retries.toString(),
            onSelect = { model.fileSettings("downloadRetries" to (it ?: retries.toString())) },
            enabled = !model.busy
        )

        Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
            Column(Modifier.weight(1f)) {
                Text("首页自动识别剪贴板新链接", style = MaterialTheme.typography.bodyLarge)
                Secondary("复制下载链接后切回应用，顶部弹出快捷接管条。")
            }
            Switch(
                checked = clipboardOn,
                onCheckedChange = { model.fileSettings("clipboardDetect" to it.toString()) },
                enabled = !model.busy
            )
        }

        Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
            Column(Modifier.weight(1f)) {
                Text("按文件后缀自动分文件夹", style = MaterialTheme.typography.bodyLarge)
                Secondary("关闭后，所有通用直链文件均直接存入默认常用目录。")
            }
            Switch(
                checked = autoSortOn,
                onCheckedChange = { model.fileSettings("autoSortBySuffix" to it.toString()) },
                enabled = !model.busy
            )
        }

        HorizontalDivider(Modifier.padding(vertical = 4.dp))
        Text("常用下载路径（可随时切换）", style = MaterialTheme.typography.titleSmall)
        ChoiceField(
            label = "默认保存路径",
            options = paths.map { it.id to "${it.name}（${it.display}）" },
            selected = defaultPathId,
            onSelect = { model.fileSettings("savedPathId" to (it ?: defaultPathId)) },
            enabled = !model.busy
        )
        paths.forEach { item ->
            Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
                Column(Modifier.weight(1f)) {
                    Text(
                        if (item.id == defaultPathId) "${item.name}（默认）" else item.name,
                        style = MaterialTheme.typography.bodyMedium,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis
                    )
                    Secondary(item.display)
                }
                if (item.id != "default") {
                    IconButton(
                        onClick = { savePaths(paths.filterNot { it.id == item.id }) },
                        enabled = !model.busy
                    ) {
                        Icon(Icons.Filled.Delete, contentDescription = "删除常用路径")
                    }
                }
            }
        }
        FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            FilledTonalButton(
                onClick = {
                    newPathName = ""
                    newPathDir = ""
                    pathError = null
                    showAddPublicPath = true
                },
                enabled = !model.busy
            ) { Text("添加下载子目录") }
            OutlinedButton(onClick = pickFolder, enabled = !model.busy) { Text("选本机自定义文件夹") }
        }

        HorizontalDivider(Modifier.padding(vertical = 4.dp))
        Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
            Text("按后缀自定义保存路径", style = MaterialTheme.typography.titleSmall, modifier = Modifier.weight(1f))
            TextButton(
                onClick = {
                    saveRules(defaultSuffixRules)
                    model.message = "已恢复默认后缀分类规则。"
                },
                enabled = !model.busy
            ) { Text("恢复默认") }
        }
        rules.forEach { rule ->
            val targetDesc = buildString {
                val matched = paths.firstOrNull { it.id == rule.targetPath }
                append(matched?.name ?: rule.targetDisplay.ifBlank { rule.targetPath.ifBlank { "跟随默认路径" } })
                if (rule.subfolder.isNotBlank()) append(" / ${rule.subfolder}")
            }
            Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
                Column(Modifier.weight(1f)) {
                    Text(rule.name, style = MaterialTheme.typography.bodyMedium)
                    Secondary("后缀：${rule.extensions.joinToString(", ")}  →  $targetDesc")
                }
                TextButton(
                    onClick = {
                        editingRule = rule
                        creatingRule = false
                        ruleName = rule.name
                        ruleExts = rule.extensions.joinToString(", ")
                        ruleTargetId = if (paths.any { it.id == rule.targetPath }) rule.targetPath else ""
                        ruleSubfolder = rule.subfolder
                        ruleError = null
                    },
                    enabled = !model.busy
                ) { Text("编辑") }
                IconButton(
                    onClick = { saveRules(rules.filterNot { it.id == rule.id }) },
                    enabled = !model.busy
                ) {
                    Icon(Icons.Filled.Delete, contentDescription = "删除后缀规则")
                }
            }
        }
        OutlinedButton(
            onClick = {
                editingRule = null
                creatingRule = true
                ruleName = ""
                ruleExts = ""
                ruleTargetId = ""
                ruleSubfolder = ""
                ruleError = null
            },
            enabled = !model.busy
        ) { Text("新增后缀规则") }
    }

    if (showAddPublicPath) {
        AlertDialog(
            onDismissRequest = { showAddPublicPath = false },
            title = { Text("添加常用下载子目录") },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    OutlinedTextField(
                        value = newPathName,
                        onValueChange = { newPathName = it },
                        label = { Text("路径名称") },
                        placeholder = { Text("例如 游戏资料") },
                        singleLine = true,
                        modifier = Modifier.fillMaxWidth()
                    )
                    OutlinedTextField(
                        value = newPathDir,
                        onValueChange = { newPathDir = it },
                        label = { Text("下载子目录") },
                        placeholder = { Text("例如 拾影工坊/游戏资料") },
                        singleLine = true,
                        modifier = Modifier.fillMaxWidth()
                    )
                    Secondary("将保存在系统 Download/ 目录下，方便所有应用直接访问。")
                    pathError?.let { Problem(it) }
                }
            },
            confirmButton = {
                TextButton(onClick = {
                    val title = newPathName.trim()
                    if (title.isEmpty()) {
                        pathError = "请填写路径名称。"
                        return@TextButton
                    }
                    val normalized = runCatching { publicDownloadPath(newPathDir) }.getOrNull()
                    if (normalized.isNullOrBlank()) {
                        pathError = "请填写有效的目录名，不要包含非法符号。"
                        return@TextButton
                    }
                    val entry = SavedDownloadPath(newId(), title, normalized, normalized)
                    savePaths(paths + entry)
                    showAddPublicPath = false
                    model.message = "已添加常用目录：$title"
                }) { Text("保存") }
            },
            dismissButton = { TextButton(onClick = { showAddPublicPath = false }) { Text("取消") } }
        )
    }

    if (creatingRule || editingRule != null) {
        AlertDialog(
            onDismissRequest = { creatingRule = false; editingRule = null },
            title = { Text(if (editingRule == null) "新增后缀规则" else "编辑后缀规则") },
            text = {
                Column(
                    Modifier.verticalScroll(rememberScrollState()),
                    verticalArrangement = Arrangement.spacedBy(8.dp)
                ) {
                    OutlinedTextField(
                        value = ruleName,
                        onValueChange = { ruleName = it },
                        label = { Text("分类名称") },
                        placeholder = { Text("例如 游戏压缩包") },
                        singleLine = true,
                        modifier = Modifier.fillMaxWidth()
                    )
                    OutlinedTextField(
                        value = ruleExts,
                        onValueChange = { ruleExts = it },
                        label = { Text("文件后缀（逗号或空格分隔）") },
                        placeholder = { Text("例如 zip, rar, 7z（填 * 表示兜底其他文件）") },
                        singleLine = true,
                        modifier = Modifier.fillMaxWidth()
                    )
                    val targetOptions = listOf("" to "跟随默认常用路径") + paths.map { it.id to "${it.name}（${it.display}）" }
                    ChoiceField(
                        label = "目标常用路径",
                        options = targetOptions,
                        selected = ruleTargetId,
                        onSelect = { ruleTargetId = it.orEmpty() },
                        enabled = true
                    )
                    OutlinedTextField(
                        value = ruleSubfolder,
                        onValueChange = { ruleSubfolder = it },
                        label = { Text("子文件夹名（可留空）") },
                        placeholder = { Text("例如 压缩包") },
                        singleLine = true,
                        modifier = Modifier.fillMaxWidth()
                    )
                    ruleError?.let { Problem(it) }
                }
            },
            confirmButton = {
                TextButton(onClick = {
                    val name = ruleName.trim()
                    val exts = ruleExts.lowercase().split(Regex("[,，\\s]+"))
                        .map { it.trim().removePrefix(".") }
                        .filter { it.isNotEmpty() }
                        .distinct()
                    if (name.isEmpty()) {
                        ruleError = "请填写分类名称。"
                        return@TextButton
                    }
                    if (exts.isEmpty()) {
                        ruleError = "请至少填写一个后缀（例如 zip 或 *）。"
                        return@TextButton
                    }
                    val sub = ruleSubfolder.trim()
                    if (sub.isNotEmpty() && runCatching { folderSegments(sub) }.isFailure) {
                        ruleError = "子文件夹名不能包含非法符号。"
                        return@TextButton
                    }
                    val chosenPath = paths.firstOrNull { it.id == ruleTargetId }
                    val updatedRule = SuffixRule(
                        id = editingRule?.id ?: newId(),
                        name = name,
                        extensions = exts,
                        targetPath = chosenPath?.id.orEmpty(),
                        subfolder = sub,
                        targetDisplay = chosenPath?.display.orEmpty()
                    )
                    val nextList = if (editingRule == null) rules + updatedRule
                    else rules.map { if (it.id == updatedRule.id) updatedRule else it }
                    saveRules(nextList)
                    creatingRule = false
                    editingRule = null
                    model.message = "已保存后缀规则：$name"
                }) { Text("保存") }
            },
            dismissButton = {
                TextButton(onClick = { creatingRule = false; editingRule = null }) { Text("取消") }
            }
        )
    }
}
