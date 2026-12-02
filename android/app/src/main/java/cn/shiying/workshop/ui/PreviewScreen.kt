package cn.shiying.workshop.ui

import android.graphics.BitmapFactory
import androidx.compose.foundation.Image
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.ImageBitmap
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import cn.shiying.workshop.OriginalFormat
import cn.shiying.workshop.TrackChoice
import cn.shiying.workshop.WorkshopViewModel
import cn.shiying.workshop.items
import cn.shiying.workshop.number
import cn.shiying.workshop.text
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

@Composable
fun PreviewScreen(model: WorkshopViewModel, paired: Boolean, modifier: Modifier = Modifier) {
    val rows = model.preview
    val presets = model.app.presets
    val selection = remember(rows) {
        mutableStateMapOf(*rows.map { it.key to it.details.optBoolean("selected", true) }.toTypedArray())
    }
    val tracks = remember(rows) { mutableStateMapOf<String, TrackChoice>() }
    var keepSource by rememberSaveable(rows.firstOrNull()?.key) { mutableStateOf(true) }
    val transcodePresets = presets.filter { it.id != "source_copy" }
    val preset = transcodePresets.first { it.id == model.conversionPreset }
    val fields = model.conversionFields
    var detailsKey by rememberSaveable { mutableStateOf<String?>(null) }
    var computer by rememberSaveable { mutableStateOf(false) }
    val canSend = paired && rows.all { it.source != null }
    val selected = rows.count { selection[it.key] == true }
    val formats = rows.associate { it.key to it.originalFormat(tracks[it.key] ?: TrackChoice(it.videoId, it.audioId)) }
    rows.firstOrNull { it.key == detailsKey }?.let { row ->
        formats[row.key]?.let { FormatDetails(row.title, it) { detailsKey = null } }
    }
    Column(modifier) {
        LazyColumn(Modifier.weight(1f), contentPadding = PaddingValues(16.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp)) {
            item {
                Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.SpaceBetween) {
                    Text("已选 " + selected + " / " + rows.size + " 项", style = MaterialTheme.typography.titleMedium)
                    TextButton(onClick = { rows.forEach { selection[it.key] = selected != rows.size } }) {
                        Text(if (selected == rows.size) "取消全选" else "全选")
                    }
                }
                model.previewWarnings.forEach { Problem(it) }
                val selectedPost = rows.mapNotNull { it.source }.distinct().singleOrNull()
                if (selectedPost?.video != null) TextButton(
                    onClick = { model.parse(listOf(selectedPost.copy(video = null))) }, enabled = !model.busy
                ) { Text("查看整条推文") }
            }
            items(rows, key = { it.key }) { row ->
                val picked = selection[row.key] == true
                val choice = tracks[row.key] ?: TrackChoice(row.videoId, row.audioId)
                SectionCard {
                    Row(Modifier.fillMaxWidth().heightIn(min = 48.dp).toggleable(
                        value = picked, role = Role.Checkbox, onValueChange = { selection[row.key] = it }),
                        verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                        Checkbox(checked = picked, onCheckedChange = null)
                        Text(row.title, style = MaterialTheme.typography.titleMedium)
                    }
                    row.details.text("localCover")?.let { PreviewCover(it) }
                    val duration = row.details.number("durationMs")?.let { formatDuration(it) }
                    val info = listOfNotNull(row.details.text("label"), duration,
                        if (row.localPath != null) "本机文件" else null).joinToString(" · ")
                    if (info.isNotBlank()) Secondary(info)
                    val format = formats.getValue(row.key)
                    Text(format.sourceLabel, style = MaterialTheme.typography.bodyMedium)
                    Secondary("无损封装预计保存 · " + format.outputLabel())
                    Secondary(format.compatibility)
                    TextButton(onClick = { detailsKey = row.key }) { Text("查看格式详情") }
                    if (row.source != null) {
                        val quality = row.details.items("qualities").map {
                            val size = if (it.optInt("height") == 0) "原始画面" else
                                it.optInt("width").toString() + " × " + it.optInt("height")
                            val fps = it.optInt("fps").takeIf { n -> n > 0 }?.let { n -> " · $n FPS" }.orEmpty()
                            it.getString("id") to (size + fps)
                        }
                        val audio = row.details.items("audioTracks").map {
                            val language = it.text("language")?.takeUnless { label -> label in setOf("und", "未标注") }
                            val kbps = it.optInt("kbps").takeIf { n -> n > 0 }?.let { n -> "$n kbps" }
                            val channels = it.optInt("channels").takeIf { n -> n > 0 }?.let { n -> "$n 声道" }
                            val embedded = if (it.optBoolean("embedded")) "视频内置" else "独立音轨"
                            it.getString("id") to listOfNotNull(language?.let { tag -> "语言 $tag" },
                                kbps, channels, embedded).joinToString(" · ")
                        }
                        if (quality.isNotEmpty()) ChoiceField("清晰度", quality, choice.video, {
                            tracks[row.key] = choice.copy(video = it)
                        }, picked)
                        if (audio.isNotEmpty()) ChoiceField("音轨", audio, choice.audio, {
                            tracks[row.key] = choice.copy(audio = it)
                        }, picked) else Secondary("这段媒体没有音轨。")
                    }
                }
            }
            item {
                SectionCard {
                    Text("保存格式", style = MaterialTheme.typography.titleMedium)
                    Row(Modifier.fillMaxWidth().heightIn(min = 48.dp).toggleable(keepSource,
                        role = Role.Switch) { keepSource = it }, verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                        Text("不转格式，保留原文件", Modifier.weight(1f), style = MaterialTheme.typography.titleSmall)
                        Switch(keepSource, onCheckedChange = null)
                    }
                    val picked = rows.filter { selection[it.key] == true }
                    val selectedFormats = picked.map { formats.getValue(it.key) }.distinct()
                    if (selectedFormats.isNotEmpty()) {
                        val summary = selectedFormats.take(3).map { "${it.sourceLabel} → ${it.outputLabel()}" }
                        summary.forEach { Secondary(it) }
                        if (selectedFormats.size > summary.size) Secondary("其他格式见上方媒体卡片。")
                        if (selectedFormats.size == 1) Secondary(selectedFormats.single().compatibility)
                        if (picked.size == 1) TextButton(onClick = { detailsKey = picked.single().key }) { Text("查看格式详情") }
                    }
                    ChoiceField("转换方案", transcodePresets.map { it.id to it.name }, preset.id, {
                        if (it != null && it != preset.id) {
                            model.conversionPreset = it
                            fields.clear()
                        }
                    }, enabled = !keepSource)
                    if (!keepSource) Secondary(preset.description)
                    if (preset.specs.isNotEmpty()) TextButton(onClick = { model.conversionEdit = !model.conversionEdit },
                        enabled = !keepSource) {
                        Text(if (model.conversionEdit) "收起高级设置" else "展开高级设置")
                    }
                    if (model.conversionEdit) AdvancedFields(preset, fields, model.conversionEndByTime, { endByTime ->
                        model.conversionEndByTime = endByTime
                        fields.remove(if (endByTime) "durationMs" else "endMs")
                    }, { key, value -> fields[key] = value }, enabled = !keepSource)
                    ChoiceField("在哪里处理",
                        if (canSend) listOf("phone" to "手机本地处理", "computer" to "交给已配对电脑")
                        else listOf("phone" to "手机本地处理"),
                        if (canSend && computer) "computer" else "phone", { computer = it == "computer" })
                    if (!paired && rows.any { it.source != null }) Secondary("想交给电脑处理，可以先在设置里配对。")
                }
            }
        }
        Surface(tonalElevation = 2.dp) {
            Column(Modifier.fillMaxWidth().navigationBarsPadding().padding(horizontal = 16.dp, vertical = 10.dp)) {
                Button(onClick = {
                    val picked = rows.filter { selection[it.key] == true }.map {
                        it to (tracks[it.key] ?: TrackChoice(it.videoId, it.audioId))
                    }
                    val target = if (keepSource) presets.first { it.id == "source_copy" } else preset
                    model.enqueue(picked, target, if (keepSource) emptyMap() else fields.toMap(), computer && canSend)
                }, enabled = selected > 0 && !model.busy, modifier = Modifier.fillMaxWidth()) {
                    Text(if (model.busy) "正在处理…" else if (computer && canSend) "交给电脑下载并保存"
                        else "下载并保存")
                }
            }
        }
    }
}

private fun OriginalFormat.outputLabel(): String = outputExtension?.let { ".$it" } ?: "保存时确定"

@Composable
private fun FormatDetails(title: String, format: OriginalFormat, close: () -> Unit) {
    AlertDialog(
        onDismissRequest = close,
        title = { Text("格式详情") },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
                Text(title, style = MaterialTheme.typography.titleSmall)
                Secondary("原文件 · ${format.sourceLabel}")
                if (format.separate) {
                    Secondary("独立音轨 · " + (format.audioExtension?.let { ".$it" } ?: "后缀未知"))
                }
                Secondary("无损封装预计保存 · ${format.outputLabel()}")
                Secondary("保留原始编码。音视频可能会合并到另一个容器。")
                Secondary(format.compatibility)
            }
        },
        confirmButton = { TextButton(onClick = close) { Text("关闭") } }
    )
}

@Composable
internal fun AdvancedFields(preset: cn.shiying.workshop.Preset, fields: Map<String, String>, endByTime: Boolean,
    onEndByTime: (Boolean) -> Unit, onChange: (String, String) -> Unit, enabled: Boolean) {
    if (preset.specs.isEmpty()) return
    ChoiceField("剪辑方式", listOf("duration" to "填写片段时长", "end" to "填写结束时间"),
        if (endByTime) "end" else "duration", { onEndByTime(it == "end") }, enabled)
    for (spec in preset.specs.filter { if (endByTime) it.key != "durationMs" else it.key != "endMs" }) {
        val unit = when (spec.key) {
            "startMs", "endMs", "durationMs" -> "（毫秒）"
            "videoKbps" -> " (kbps)"
            "maxWidth", "maxHeight", "gifWidth" -> "（像素）"
            else -> ""
        }
        OutlinedTextField(value = fields[spec.key].orEmpty(), onValueChange = { onChange(spec.key, it) },
            label = { Text(spec.title + unit) }, enabled = enabled,
            placeholder = { Text(spec.default?.let { "默认 $it" } ?: "自动") },
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
            singleLine = true, modifier = Modifier.fillMaxWidth())
    }
}

@Composable
private fun PreviewCover(path: String) {
    val cover by produceState<ImageBitmap?>(initialValue = null, key1 = path) {
        value = withContext(Dispatchers.IO) {
            val options = BitmapFactory.Options().apply { inJustDecodeBounds = true }
            BitmapFactory.decodeFile(path, options)
            if (options.outWidth !in 1..8192 || options.outHeight !in 1..8192) return@withContext null
            options.inJustDecodeBounds = false
            while (maxOf(options.outWidth, options.outHeight) / options.inSampleSize.coerceAtLeast(1) > 640) {
                options.inSampleSize = options.inSampleSize.coerceAtLeast(1) * 2
            }
            BitmapFactory.decodeFile(path, options)?.asImageBitmap()
        }
    }
    cover?.let {
        Image(it, contentDescription = "媒体缩略图", modifier = Modifier.fillMaxWidth().height(132.dp),
            contentScale = ContentScale.Crop)
    }
}

internal fun formatDuration(ms: Long): String {
    val seconds = ms / 1000
    return if (seconds < 60) "$seconds 秒" else (seconds / 60).toString() + " 分 " + seconds % 60 + " 秒"
}
