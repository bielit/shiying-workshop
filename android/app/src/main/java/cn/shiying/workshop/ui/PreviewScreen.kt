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
    var presetId by rememberSaveable(rows.any { it.localPath != null }) { mutableStateOf("mp4_hd") }
    val preset = presets.first { it.id == presetId }
    val fields = remember(preset.id) { mutableStateMapOf<String, String>() }
    var edit by rememberSaveable { mutableStateOf(false) }
    var endByTime by rememberSaveable { mutableStateOf(false) }
    var computer by rememberSaveable { mutableStateOf(false) }
    val canSend = paired && rows.all { it.source != null }
    val selected = rows.count { selection[it.key] == true }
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
                    if (row.source != null) {
                        val quality = row.details.items("qualities").map {
                            val size = if (it.optInt("height") == 0) "原始画面" else
                                it.optInt("width").toString() + " × " + it.optInt("height")
                            val fps = it.optInt("fps").takeIf { n -> n > 0 }?.let { n -> " · $n 帧" }.orEmpty()
                            it.getString("id") to (size + fps)
                        }
                        val audio = row.details.items("audioTracks").map {
                            val language = it.text("language")?.takeUnless { label -> label in setOf("und", "未标注") }
                            val kbps = it.optInt("kbps").takeIf { n -> n > 0 }?.let { n -> "$n 千比特每秒" }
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
                    ChoiceField("转换方案", presets.map { it.id to it.name }, preset.id, { presetId = it ?: presetId })
                    Secondary(preset.description)
                    val estimated = when (preset.id) {
                        "mp4_hd" -> if (fields.values.all { it.isBlank() })
                            "预计优先极速封装，画面或音轨规格不兼容时再转换。"
                            else "按高级参数处理，检查媒体后确定封装或重编码。"
                        "mp4_chat" -> "预计重新压缩画面和声音。"
                        "audio_mp3" -> "预计将音轨编码为 MP3。"
                        "audio_m4a" -> "兼容的 AAC 音轨可直接封装，其余音轨会转换。"
                        "gif_clip" -> "预计截取片段并编码为循环动图。"
                        else -> "预计直接封装原始画面和音轨。"
                    }
                    Secondary(estimated)
                    if (preset.specs.isNotEmpty()) TextButton(onClick = { edit = !edit }) {
                        Text(if (edit) "收起高级设置" else "展开高级设置")
                    }
                    if (edit && preset.specs.isNotEmpty()) {
                        ChoiceField("剪辑方式", listOf("duration" to "填写片段时长", "end" to "填写结束时间"),
                            if (endByTime) "end" else "duration", {
                                endByTime = it == "end"
                                fields.remove(if (endByTime) "durationMs" else "endMs")
                            })
                        for (spec in preset.specs.filter { if (endByTime) it.key != "durationMs" else it.key != "endMs" }) {
                            val unit = when (spec.key) {
                                "startMs", "endMs", "durationMs" -> "（毫秒）"
                                "videoKbps" -> "（千比特每秒）"
                                "maxWidth", "maxHeight", "gifWidth" -> "（像素）"
                                else -> ""
                            }
                            OutlinedTextField(value = fields[spec.key].orEmpty(), onValueChange = { fields[spec.key] = it },
                                label = { Text(spec.title + unit) },
                                placeholder = { Text(spec.default?.let { "默认 $it" } ?: "自动") },
                                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                                singleLine = true, modifier = Modifier.fillMaxWidth())
                        }
                    }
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
                    model.enqueue(picked, preset, fields.toMap(), computer && canSend)
                }, enabled = selected > 0 && !model.busy, modifier = Modifier.fillMaxWidth()) {
                    Text(if (model.busy) "正在处理…" else if (computer && canSend) "交给电脑下载并保存"
                        else if (rows.all { it.localPath != null }) "转格式并保存" else "下载并保存")
                }
            }
        }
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
