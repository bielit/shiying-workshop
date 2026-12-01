package cn.shiying.workshop.ui

import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import android.content.ClipData
import android.content.ClipboardManager
import cn.shiying.workshop.DEFAULT_FILE_FOLDER
import cn.shiying.workshop.DirectoryTarget
import cn.shiying.workshop.OpenCategory
import cn.shiying.workshop.defaultDownloadPath
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import java.text.DateFormat
import java.util.Date
import cn.shiying.workshop.filenameExtension
import androidx.compose.ui.unit.dp
import cn.shiying.workshop.Page
import cn.shiying.workshop.WorkshopViewModel
import cn.shiying.workshop.data.LocalAsset

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun LibraryScreen(model: WorkshopViewModel, local: List<LocalAsset>, settings: Map<String, String>, paired: Boolean,
    open: (String, String, OpenCategory, Boolean, String?) -> Unit,
    queryOpenApps: (String, String?) -> List<Pair<String, String>>,
    assetDirectory: (LocalAsset) -> DirectoryTarget, openDirectory: (DirectoryTarget) -> Unit,
    share: (String, String) -> Unit, modifier: Modifier = Modifier) {
    var section by rememberSaveable { mutableStateOf("media") }
    var openAssetId by rememberSaveable { mutableStateOf<String?>(null) }
    var showMediaFolders by remember { mutableStateOf(false) }
    val remote = section == "computer"
    val files = section == "file"
    val displayed = local.filter { it.category == section }
    val context = LocalContext.current
    val formatter = remember { DateFormat.getDateTimeInstance(DateFormat.SHORT, DateFormat.SHORT) }
    displayed.firstOrNull { it.id == openAssetId }?.let { asset ->
        val category = OpenCategory.fromAsset(asset.category, asset.mime)
        OpenAppDialog("选择打开方式", asset.mime, asset.uri, queryOpenApps,
            onDismiss = { openAssetId = null },
            onApp = { app, makeDefault ->
                openAssetId = null
                if (makeDefault) model.setOpenApp(category, app, makeDefault = true)
                open(asset.uri, asset.mime, category, false, app.first)
            },
            onChooser = {
                openAssetId = null
                open(asset.uri, asset.mime, category, true, null)
            },
            selectedPackage = settings[category.settingsKey])
    }
    var attempted by remember { mutableStateOf(false) }
    LaunchedEffect(remote, paired, model.busy) {
        if (remote && paired && !model.assetsLoaded && !attempted && !model.busy) {
            attempted = true
            model.loadAssets(next = false)
        }
    }
    LazyColumn(modifier, contentPadding = PaddingValues(16.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
        item {
            FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                for ((key, caption) in listOf("media" to "影音成品", "file" to "通用下载", "computer" to "电脑成品")) {
                    FilterChip(selected = section == key, onClick = { section = key; attempted = false },
                        label = { Text(caption) })
                }
            }
            if (!remote) Box {
                OutlinedButton(onClick = {
                    when {
                        files -> defaultDownloadPath(settings).let { openDirectory(DirectoryTarget(it.display, it.path)) }
                        settings["destination"] == "downloads" -> openDirectory(DirectoryTarget(DEFAULT_FILE_FOLDER))
                        else -> showMediaFolders = true
                    }
                }) { Text("打开文件目录") }
                DropdownMenu(showMediaFolders, onDismissRequest = { showMediaFolders = false }) {
                    for ((caption, folder) in listOf("视频目录" to "Movies", "音频目录" to "Music", "图片目录" to "Pictures")) {
                        DropdownMenuItem(text = { Text(caption) }, onClick = {
                            showMediaFolders = false
                            openDirectory(DirectoryTarget("$folder/拾影工坊"))
                        })
                    }
                }
            }
        }
        if (!remote) {
            if (displayed.isEmpty()) item {
                Secondary(if (files) "还没有通用下载。可在首页粘贴文件直链。" else "手机上还没有影音成品。")
            }
            items(displayed, key = { it.id }) { asset ->
                val category = OpenCategory.fromAsset(asset.category, asset.mime)
                val directory by produceState<DirectoryTarget?>(null, asset) {
                    value = withContext(Dispatchers.IO) { assetDirectory(asset) }
                }
                SectionCard {
                    Text(asset.name, style = MaterialTheme.typography.titleMedium)
                    if (files) {
                        val ext = filenameExtension(asset.name)
                        Secondary(listOf(ext.takeIf { it.isNotEmpty() }?.let { ".$it" } ?: "无后缀",
                            formatBytes(asset.size), formatter.format(Date(asset.created))).joinToString(" · "))
                    } else {
                        Secondary(listOfNotNull(formatBytes(asset.size), asset.duration?.let { formatDuration(it) }).joinToString(" · "))
                    }
                    Secondary(directory?.displayPath ?: asset.displayFolder ?: "正在读取保存位置…")
                    if (files) asset.sourceUrl?.let { Secondary(it) }
                    FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                        TextButton(onClick = { open(asset.uri, asset.mime, category, false, null) }) { Text("打开") }
                        TextButton(onClick = { openAssetId = asset.id }, enabled = !model.busy) { Text("打开方式") }
                        TextButton(onClick = { directory?.let(openDirectory) }, enabled = directory != null) { Text("打开目录") }
                        if (files) TextButton(onClick = { share(asset.uri, asset.mime) }) { Text("分享") }
                    }
                    if (files) {
                        FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                            asset.sourceUrl?.let { url ->
                                TextButton(onClick = {
                                    context.getSystemService(ClipboardManager::class.java)
                                        ?.setPrimaryClip(ClipData.newPlainText("原链接", url))
                                }) { Text("复制原链接") }
                                TextButton(onClick = { model.receiveView(url) }) { Text("重新下载") }
                            }
                            TextButton(onClick = { model.removeFileHistory(asset.id) }, enabled = !model.busy) {
                                Text("移除记录")
                            }
                        }
                    }
                }
            }
        } else if (!paired) item {
            SectionCard {
                Text("先连接电脑", style = MaterialTheme.typography.titleMedium)
                Secondary("配对后，可以浏览电脑上的视频、动图和音频。")
                Button(onClick = { model.page = Page.Settings }) { Text("去设置配对") }
            }
        } else {
            item {
                TextButton(onClick = { model.loadAssets(next = false) }, enabled = !model.busy) {
                    Text(if (model.busy) "正在读取…" else "刷新电脑成品库")
                }
                if (model.remoteAssets.isEmpty() && model.assetsLoaded) Secondary("电脑成品库暂时是空的。")
            }
            items(model.remoteAssets, key = { it.id }) { asset ->
                val saved = local.any { it.owner.endsWith(":" + asset.id) && it.sha256 == asset.sha256 }
                SectionCard {
                    Text(asset.name, style = MaterialTheme.typography.titleMedium)
                    Secondary(listOfNotNull(formatBytes(asset.size), asset.duration?.let { formatDuration(it) }).joinToString(" · "))
                    FilledTonalButton(onClick = { model.saveAsset(asset) }, enabled = !model.busy && !saved) {
                        Text(if (saved) "已保存到手机" else "保存到手机")
                    }
                }
            }
            if (model.nextAssets != null) item {
                TextButton(onClick = { model.loadAssets(next = true) }, enabled = !model.busy) { Text("加载更多") }
            }
        }
    }
}
