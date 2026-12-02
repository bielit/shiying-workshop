package cn.shiying.workshop.ui

import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.selection.toggleable
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.unit.dp
import cn.shiying.workshop.LocalMediaKind
import cn.shiying.workshop.R
import cn.shiying.workshop.WorkshopViewModel

@Composable
fun ConvertScreen(model: WorkshopViewModel, pickMedia: () -> Unit, modifier: Modifier = Modifier) {
    val inputs = model.convertInputs
    val presets = model.app.presets
    val selected = inputs.count { it.selected }
    val videos = inputs.filter { it.info.kind == LocalMediaKind.Video }
    val ready = !model.busy && !model.inspectingMedia
    val rejected = inputs.count { it.info.kind == LocalMediaKind.Unsupported }

    Column(modifier) {
        LazyColumn(Modifier.weight(1f), contentPadding = PaddingValues(16.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp)) {
            item {
                Card(onClick = pickMedia, enabled = ready, modifier = Modifier.fillMaxWidth(),
                    shape = MaterialTheme.shapes.extraLarge,
                    colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.primaryContainer,
                        contentColor = MaterialTheme.colorScheme.onPrimaryContainer)) {
                    Row(Modifier.padding(20.dp).heightIn(min = 56.dp), verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(16.dp)) {
                        Icon(painterResource(R.drawable.ic_convert), contentDescription = null)
                        Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
                            Text("添加本机文件", style = MaterialTheme.typography.titleLarge)
                            Text("支持多选视频和音频", style = MaterialTheme.typography.bodyMedium)
                        }
                    }
                }
            }
            if (model.inspectingMedia) item {
                LinearProgressIndicator(Modifier.fillMaxWidth())
                Secondary("正在读取文件并检查影音轨道…")
            } else if (inputs.isEmpty()) item {
                Secondary("添加文件后，可为每项选择目标格式。")
            }
            if (videos.size > 1 || rejected > 0) item {
                Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
                    if (videos.size > 1) {
                        val batchPresets = presets.filter { preset -> videos.all { it.info.allows(preset.id) } }
                        val current = videos.map { it.preset }.distinct().singleOrNull()
                        ChoiceField("批量设置视频", listOf(null to "格式各异") + batchPresets.map { it.id to it.name },
                            current, { it?.let { preset -> model.setConvertPreset(null, preset) } }, !model.busy)
                    }
                    if (rejected > 0) TextButton(onClick = { model.removeConvertInputs() }, enabled = !model.busy) {
                        Text("清空不支持项（$rejected）")
                    }
                }
            }
            items(inputs, key = { it.id }) { input ->
                SectionCard {
                    val supported = input.info.kind != LocalMediaKind.Unsupported
                    val label = when (input.info.kind) {
                        LocalMediaKind.Video -> if (input.info.format?.hasAudio == true) "视频" else "无声视频"
                        LocalMediaKind.Audio -> "纯音频"
                        LocalMediaKind.Unsupported -> "不支持转换"
                    }
                    StatusBadge(label, if (supported) BadgeTone.Positive else BadgeTone.Problem)
                    if (supported) {
                        Row(Modifier.fillMaxWidth().heightIn(min = 48.dp).toggleable(input.selected,
                            enabled = !model.busy, role = Role.Checkbox) { model.setConvertSelection(input.id, it) },
                            verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                            Checkbox(input.selected, onCheckedChange = null, enabled = !model.busy)
                            Text(input.name, style = MaterialTheme.typography.titleMedium)
                        }
                    } else Text(input.name, style = MaterialTheme.typography.titleMedium)
                    val facts = listOfNotNull(input.info.format?.sourceLabel, input.info.resolution,
                        input.info.duration?.let(::formatDuration), input.size?.let(::formatBytes))
                    if (facts.isNotEmpty()) Secondary(facts.joinToString(" · "))
                    input.info.reason?.let { Problem(it) }
                    if (supported) {
                        val options = presets.filter { input.info.allows(it.id) }
                        ChoiceField("目标格式", options.map { it.id to it.name }, input.preset,
                            { it?.let { preset -> model.setConvertPreset(input.id, preset) } }, !model.busy)
                        val target = options.first { it.id == input.preset }
                        var edit by rememberSaveable(input.preset) { mutableStateOf(false) }
                        var endByTime by rememberSaveable(input.preset) { mutableStateOf("endMs" in input.advanced) }
                        if (target.specs.isNotEmpty()) TextButton(onClick = { edit = !edit }, enabled = !model.busy) {
                            Text(if (edit) "收起高级设置" else "展开高级设置")
                        }
                        if (edit) AdvancedFields(target, input.advanced, endByTime, { byEnd ->
                            endByTime = byEnd
                            model.setConvertField(input.id, if (byEnd) "durationMs" else "endMs", null)
                        }, { key, value -> model.setConvertField(input.id, key, value) }, enabled = !model.busy)
                    }
                    TextButton(onClick = { model.removeConvertInputs(input.id) }, enabled = !model.busy) {
                        Text("移除")
                    }
                }
            }
        }
        if (inputs.isNotEmpty()) Surface(tonalElevation = 2.dp) {
            Column(Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 10.dp)) {
                Button(onClick = model::enqueueConversion, enabled = ready && selected > 0,
                    modifier = Modifier.fillMaxWidth()) {
                    Text(if (selected == 0) "开始转换" else "开始转换（$selected 项）")
                }
            }
        }
    }
}
