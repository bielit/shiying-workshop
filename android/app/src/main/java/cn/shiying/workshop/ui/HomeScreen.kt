package cn.shiying.workshop.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.AssistChip
import androidx.compose.material3.TextButton
import androidx.compose.material3.Button
import androidx.compose.material3.FilledTonalButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.ui.Modifier
import androidx.compose.runtime.Composable
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import cn.shiying.workshop.Page
import cn.shiying.workshop.QueueSection
import cn.shiying.workshop.WorkshopViewModel
import cn.shiying.workshop.extractLinks
import cn.shiying.workshop.startsWithMagnet
import cn.shiying.workshop.visibleLink

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun HomeScreen(model: WorkshopViewModel, settings: Map<String, String>, paste: () -> Unit, pickTorrent: () -> Unit) {
    val magnetInput = startsWithMagnet(model.input)
    if (settings["clipboardDetect"] != "false" && model.clipboardLink != null) SectionCard {
        val magnet = startsWithMagnet(model.clipboardLink.orEmpty())
        Text(if (magnet) "检测到磁力链接" else "检测到剪贴板新链接", style = MaterialTheme.typography.titleMedium)
        if (!magnet) Secondary(visibleLink(model.clipboardLink.orEmpty()))
        FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
            if (magnet) {
                FilledTonalButton(onClick = { model.useClipboard(false) }) { Text("立即解析磁力") }
            } else {
                TextButton(onClick = { model.useClipboard(false) }, enabled = !model.busy) { Text("解析视频") }
                FilledTonalButton(onClick = { model.useClipboard(true) }, enabled = !model.busy) { Text("多线程直链下载") }
            }
            TextButton(onClick = { model.useClipboard(null) }) { Text("忽略") }
        }
    }
    SectionCard {
        Text("添加下载", style = MaterialTheme.typography.titleLarge)
        Secondary("支持网页视频、文件直链、磁力链接或种子文件。")
        OutlinedTextField(value = model.input, onValueChange = { model.input = it },
            modifier = Modifier.fillMaxWidth(), label = { Text("链接") },
            placeholder = { Text("可以粘贴一条或多条分享文字") },
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri), minLines = 3, maxLines = 7,
            isError = model.homeError != null)
        if (!magnetInput && extractLinks(model.input).any { it.xPost }) AssistChip(onClick = {},
            enabled = false, label = { Text("已识别 X 链接") })
        model.homeError?.let {
            Problem(it)
            model.homeDiagnostic?.let { details -> DiagnosticButton(details) }
        }
        FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            TextButton(onClick = paste, enabled = !model.busy) { Text("粘贴") }
            Button(onClick = { if (magnetInput) model.addMagnet(model.input) else model.parse() },
                enabled = (magnetInput || !model.busy) && model.input.isNotBlank()) {
                Text(if (magnetInput) "解析磁力链接" else "解析视频")
            }
            if (!magnetInput) FilledTonalButton(onClick = { model.probeFile() },
                enabled = !model.busy && model.input.isNotBlank()) { Text("检查直链") }
            FilledTonalButton(onClick = pickTorrent) { Text("导入种子文件") }
        }
    }
    if (!magnetInput) model.filePreview?.let { FileDownloadCard(model, it, settings) }
    TextButton(onClick = {
        model.queueSection = QueueSection.Parses
        model.page = Page.Queue
    }) { Text("查看解析记录") }
}
