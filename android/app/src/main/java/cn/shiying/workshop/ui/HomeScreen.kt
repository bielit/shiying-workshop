package cn.shiying.workshop.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Delete
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.AssistChip
import androidx.compose.material3.TextButton
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.FilledTonalButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import cn.shiying.workshop.WorkshopViewModel
import cn.shiying.workshop.extractLinks
import cn.shiying.workshop.visibleLink
import java.text.DateFormat
import java.util.Date

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun HomeScreen(model: WorkshopViewModel, settings: Map<String, String>, paste: () -> Unit, chooseMedia: () -> Unit) {
    if (settings["clipboardDetect"] != "false" && model.clipboardLink != null) SectionCard {
        Text("检测到剪贴板新链接", style = MaterialTheme.typography.titleMedium)
        Secondary(visibleLink(model.clipboardLink.orEmpty()))
        FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
            TextButton(onClick = { model.useClipboard(false) }, enabled = !model.busy) { Text("解析视频") }
            FilledTonalButton(onClick = { model.useClipboard(true) }, enabled = !model.busy) { Text("多线程直链下载") }
            TextButton(onClick = { model.useClipboard(null) }) { Text("忽略") }
        }
    }
    SectionCard {
        Text("网页或文件链接", style = MaterialTheme.typography.titleLarge)
        OutlinedTextField(value = model.input, onValueChange = { model.input = it },
            modifier = Modifier.fillMaxWidth(), label = { Text("链接") },
            placeholder = { Text("可以粘贴一条或多条分享文字") },
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri), minLines = 3, maxLines = 7,
            isError = model.homeError != null)
        if (extractLinks(model.input).any { it.xPost }) AssistChip(onClick = {},
            enabled = false, label = { Text("已识别 X 链接") })
        model.homeError?.let {
            Problem(it)
            model.homeDiagnostic?.let { details -> DiagnosticButton(details) }
        }
        FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            TextButton(onClick = paste, enabled = !model.busy) { Text("粘贴") }
            Button(onClick = { model.parse() }, enabled = !model.busy && model.input.isNotBlank()) { Text("解析视频") }
            FilledTonalButton(onClick = { model.probeFile() }, enabled = !model.busy && model.input.isNotBlank()) {
                Text("直链高速下")
            }
        }
    }
    model.filePreview?.let { FileDownloadCard(model, it, settings) }
    Card(onClick = chooseMedia, enabled = !model.busy, modifier = Modifier.fillMaxWidth()) {
        Column(Modifier.padding(20.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            Text("选本机视频转格式", style = MaterialTheme.typography.titleMedium)
            Secondary("支持一次选多个视频或音频。转换后的文件会单独保存。")
        }
    }
    ParseHistoryCard(model)
}

@Composable
private fun ParseHistoryCard(model: WorkshopViewModel) {
    val records by model.history.collectAsState()
    var confirmClear by remember { mutableStateOf(false) }
    val formatter = remember { DateFormat.getDateTimeInstance(DateFormat.SHORT, DateFormat.SHORT) }
    SectionCard {
        Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
            Text("历史解析（最近 20 条）", Modifier.weight(1f), style = MaterialTheme.typography.titleMedium)
            TextButton(onClick = { confirmClear = true }, enabled = records.isNotEmpty() && !model.busy) {
                Text("清空")
            }
        }
        if (records.isEmpty()) Secondary("解析网页后可从这里继续下载。")
        for (record in records) {
            Card(onClick = { model.reopenParse(record.id) }, enabled = !model.busy,
                modifier = Modifier.fillMaxWidth()) {
                Row(Modifier.fillMaxWidth().padding(start = 14.dp, top = 8.dp, bottom = 8.dp, end = 4.dp),
                    verticalAlignment = Alignment.CenterVertically) {
                    Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(3.dp)) {
                        Text(record.title, maxLines = 2, overflow = TextOverflow.Ellipsis,
                            style = MaterialTheme.typography.titleSmall)
                        val host = if (record.isX) "推特" else visibleLink(record.sourceUrl)
                        Secondary("$host · ${record.count} 项 · ${formatter.format(Date(record.createdAt))}")
                    }
                    IconButton(onClick = { model.removeParse(record.id) }, enabled = !model.busy) {
                        Icon(Icons.Filled.Delete, contentDescription = "移除解析记录")
                    }
                }
            }
        }
    }
    if (confirmClear) AlertDialog(
        onDismissRequest = { confirmClear = false },
        title = { Text("清空历史解析") },
        text = { Text("清空最近的解析记录？") },
        confirmButton = { TextButton(onClick = { confirmClear = false; model.removeParse() }) { Text("清空") } },
        dismissButton = { TextButton(onClick = { confirmClear = false }) { Text("取消") } }
    )
}
