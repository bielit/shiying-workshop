package cn.shiying.workshop

import android.Manifest
import android.app.Activity
import android.app.DownloadManager
import android.content.ClipData
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.DocumentsContract
import android.provider.MediaStore
import android.provider.OpenableColumns
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.runtime.collectAsState
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.SideEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.lifecycleScope
import androidx.core.content.IntentCompat
import androidx.core.view.WindowCompat
import cn.shiying.workshop.data.LocalAsset
import cn.shiying.workshop.lan.PairOffer
import cn.shiying.workshop.service.MediaTaskService
import cn.shiying.workshop.service.TaskNotifications
import cn.shiying.workshop.torrent.TorrentService
import cn.shiying.workshop.ui.ChineseScannerActivity
import cn.shiying.workshop.ui.WorkshopTheme
import cn.shiying.workshop.ui.WorkshopUi
import cn.shiying.workshop.ui.useWorkshopDarkTheme
import com.journeyapps.barcodescanner.ScanContract
import com.journeyapps.barcodescanner.ScanOptions
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

class MainActivity : ComponentActivity() {
    private lateinit var model: WorkshopViewModel
    private var explainNotifications by mutableStateOf(false)
    private var windowFocused by mutableStateOf(false)
    private var directoryFallback by mutableStateOf<String?>(null)
    private var cookieDomains = "x.com, twitter.com"
    private var startMediaAfterNotification = false

    private val notificationPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) { allowed ->
        if (!allowed) model.message = "可以在应用的队列页查看处理进度。"
        finishNotificationPrompt()
    }
    private val cameraPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) { allowed ->
        if (allowed) openScanner() else model.message = "相机权限未开启，可以手动输入电脑地址和配对码。"
    }
    private val scanner = registerForActivityResult(ScanContract()) { scan ->
        scan.contents?.let { text -> model.pair { PairOffer.qr(text) } }
    }
    private val pickMedia = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        val data = result.data
        if (result.resultCode != Activity.RESULT_OK || data == null) return@registerForActivityResult
        val uris = buildList {
            data.data?.let { add(it) }
            data.clipData?.let { clip -> repeat(clip.itemCount) { index -> clip.getItemAt(index).uri?.let { add(it) } } }
        }.filter { it.scheme == "content" }.distinct()
        if (uris.isNotEmpty()) {
            model.importMedia(uris)
        }
    }
    private val pickCookies = registerForActivityResult(ActivityResultContracts.OpenDocument()) { uri ->
        if (uri != null) model.importCookies(uri, cookieDomains)
    }
    private val pickTorrent = registerForActivityResult(ActivityResultContracts.OpenDocument()) { uri ->
        if (uri != null) model.addTorrentUri(uri)
    }

    private val pickFolder = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        val data = result.data
        val uri = data?.data
        if (result.resultCode != Activity.RESULT_OK || data == null || uri == null) return@registerForActivityResult
        val grants = Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION
        runCatching {
            require(DocumentsContract.isTreeUri(uri) && (data.flags and grants) == grants)
            contentResolver.takePersistableUriPermission(uri, grants)
            val id = DocumentsContract.getTreeDocumentId(uri)
            val document = DocumentsContract.buildDocumentUriUsingTree(uri, id)
            val name = contentResolver.query(document, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)
                ?.use { if (it.moveToFirst()) it.getString(0) else null } ?: id
            val display = if (uri.authority == "com.android.externalstorage.documents" && ':' in id)
                id.replaceFirst(':', '/') else name
            model.treePick = SavedDownloadPath(newId(), name, uri.toString(), display)
        }.onFailure { model.message = "无法取得该文件夹的持久读写授权，请换一个可写目录。" }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        model = ViewModelProvider(this)[WorkshopViewModel::class.java]
        cookieDomains = savedInstanceState?.getString("cookieDomains") ?: cookieDomains
        explainNotifications = savedInstanceState?.getBoolean("notificationDialog") == true
        startMediaAfterNotification = savedInstanceState?.getBoolean("startMediaAfterNotification") == true
        if (savedInstanceState == null) receive(intent)
        setContent {
            val settings = model.app.repo.settings.collectAsState().value
            val darkTheme = useWorkshopDarkTheme(settings["appearance"])
            SideEffect {
                val bars = WindowCompat.getInsetsController(window, window.decorView)
                bars.isAppearanceLightStatusBars = !darkTheme
                bars.isAppearanceLightNavigationBars = !darkTheme
            }
            WorkshopTheme(darkTheme) {
                LaunchedEffect(model.startQueue) {
                    if (model.startQueue) {
                        model.startQueue = false
                        askForNotifications(startMedia = true)
                    }
                }
                LaunchedEffect(model.askTorrentNotifications) {
                    if (model.askTorrentNotifications) {
                        model.askTorrentNotifications = false
                        askForNotifications(startMedia = false)
                    }
                }
                LaunchedEffect(model) {
                    model.torrentNotice.collect { notice -> notice?.let { model.message = it } }
                }
                LaunchedEffect(model.busy) { model.consumeView() }
                WorkshopUi(model, ::paste, ::chooseMedia, ::chooseTorrent, ::chooseCookies, ::scan, ::openMedia,
                    ::queryOpenApps, ::assetDirectory, ::openDirectory,
                    ::shareFile, ::chooseFolder, windowFocused, ::detectClipboard) { job, action ->
                    if (action == "delete") {
                        model.deleteJob(job.id) {
                            runCatching { MediaTaskService.stop(this, "cancel", job.id) }.onFailure {
                                model.message = "已登记移除，任务停止后会从队列清除。"
                            }
                        }
                    } else if (job.state in setOf("running", "pausing") && action in setOf("pause", "cancel")) {
                        runCatching { MediaTaskService.stop(this, action, job.id) }.onFailure {
                            model.message = "任务可能已经结束，请刷新队列再试。"
                        }
                    } else model.localAction(job, action)
                }
                directoryFallback?.let { path ->
                    AlertDialog(
                        onDismissRequest = { directoryFallback = null },
                        title = { Text("文件目录") },
                        text = { Text(path) },
                        confirmButton = {
                            TextButton(onClick = {
                                val clipboard = getSystemService(android.content.ClipboardManager::class.java)
                                clipboard?.setPrimaryClip(ClipData.newPlainText("文件目录", path))
                                directoryFallback = null
                            }) { Text("复制路径") }
                        },
                        dismissButton = { TextButton(onClick = { directoryFallback = null }) { Text("关闭") } }
                    )
                }
                if (explainNotifications) AlertDialog(
                    onDismissRequest = ::finishNotificationPrompt,
                    title = { Text("在通知栏查看进度") },
                    text = { Text("允许通知后，可以在应用外查看进度或暂停任务。也可以只在应用里查看。") },
                    confirmButton = { TextButton(onClick = {
                        explainNotifications = false
                        notificationPermission.launch(Manifest.permission.POST_NOTIFICATIONS)
                    }) { Text("允许通知") } },
                    dismissButton = { TextButton(onClick = ::finishNotificationPrompt) {
                        Text("先不用")
                    } }
                )
            }
        }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        outState.putString("cookieDomains", cookieDomains)
        outState.putBoolean("notificationDialog", explainNotifications)
        outState.putBoolean("startMediaAfterNotification", startMediaAfterNotification)
        super.onSaveInstanceState(outState)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        receive(intent)
    }

    override fun onResume() {
        super.onResume()
        model.app.torrents.onForeground()
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        windowFocused = hasFocus
    }

    private fun detectClipboard() {
        if (!windowFocused || model.page != Page.Home) return
        val clipboard = getSystemService(Context.CLIPBOARD_SERVICE) as android.content.ClipboardManager
        runCatching { clipText(clipboard.primaryClip) }.getOrNull()?.let(model::detectClipboard)
    }

    private fun receive(intent: Intent) {
        if (intent.action == TorrentService.SHOW_QUEUE) {
            model.closeTorrentSheet()
            model.queueSection = QueueSection.Torrents
            model.page = Page.Queue
            return
        }
        if (receiveTorrent(intent)) return
        viewDownloadUrl(intent.action, intent.dataString)?.let {
            model.receiveView(it)
            return
        }
        if (intent.action == TaskNotifications.SHOW_QUEUE) model.page = Page.Queue
        if (intent.action != Intent.ACTION_SEND || intent.type != "text/plain") return
        val direct = intent.getCharSequenceExtra(Intent.EXTRA_TEXT)?.toString()
        val text = direct?.takeIf { it.isNotBlank() } ?: clipText(intent.clipData)
        model.receiveShare(text.orEmpty().take(128 * 1024))
    }

    private fun receiveTorrent(intent: Intent): Boolean {
        if (intent.action == Intent.ACTION_VIEW && intent.scheme.equals("magnet", ignoreCase = true)) {
            model.addMagnet(intent.dataString.orEmpty())
            return true
        }
        val torrentType = intent.type in torrentMimeTypes
        val uri = when (intent.action) {
            Intent.ACTION_VIEW -> intent.data
            Intent.ACTION_SEND -> runCatching {
                IntentCompat.getParcelableExtra(intent, Intent.EXTRA_STREAM, Uri::class.java)
                    ?: intent.clipData?.takeIf { it.itemCount > 0 }?.getItemAt(0)?.uri
            }.getOrNull()
            else -> null
        }
        val file = uri?.takeIf { it.scheme in setOf("content", "file") }
        if (file != null && (torrentType || file.lastPathSegment?.endsWith(".torrent", ignoreCase = true) == true)) {
            model.addTorrentUri(file)
            return true
        }
        if (torrentType) {
            model.message = "没有收到可读取的种子文件。"
            return true
        }
        if (file?.scheme == "content" && (intent.type == null || intent.type == "application/octet-stream")) {
            lifecycleScope.launch {
                val namedTorrent = withContext(Dispatchers.IO) {
                    runCatching {
                        contentResolver.query(file, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use {
                            it.moveToFirst() && it.getString(0)?.endsWith(".torrent", ignoreCase = true) == true
                        } == true
                    }.getOrDefault(false)
                }
                if (namedTorrent) model.addTorrentUri(file)
                else model.message = "没有收到可识别的种子文件。可在首页手动导入。"
            }
            return true
        }
        return false
    }

    private fun clipText(clip: ClipData?): String? = clip?.let {
        (0 until minOf(it.itemCount, 32)).mapNotNull { i -> it.getItemAt(i).text?.toString() }
            .joinToString("\n").ifBlank { null }
    }

    private fun paste() {
        val clipboard = getSystemService(Context.CLIPBOARD_SERVICE) as android.content.ClipboardManager
        val text = clipText(clipboard.primaryClip)
        if (text.isNullOrBlank()) model.message = "剪贴板里没有文字。" else model.input = text.take(128 * 1024)
    }

    private fun chooseMedia() {
        pickMedia.launch(Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
            .setType("*/*").putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true)
            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION))
    }

    private fun chooseTorrent() {
        pickTorrent.launch(torrentMimeTypes + "application/octet-stream")
    }

    private fun chooseFolder() {
        pickFolder.launch(Intent(Intent.ACTION_OPEN_DOCUMENT_TREE).addFlags(
            Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION or
                Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION or Intent.FLAG_GRANT_PREFIX_URI_PERMISSION))
    }

    private fun shareFile(uri: String, mime: String) {
        runCatching {
            val file = Uri.parse(uri)
            val intent = Intent(Intent.ACTION_SEND).setType(mime)
                .putExtra(Intent.EXTRA_STREAM, file)
                .apply {
                    clipData = ClipData.newRawUri("下载文件", file)
                    addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                }
            startActivity(Intent.createChooser(intent, "分享文件"))
        }.onFailure { model.message = "系统暂时无法分享这个文件。" }
    }

    private fun chooseCookies(domains: String) {
        cookieDomains = domains
        pickCookies.launch(arrayOf("text/plain", "application/octet-stream"))
    }

    private fun scan() {
        if (checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) openScanner()
        else cameraPermission.launch(Manifest.permission.CAMERA)
    }

    private fun openScanner() {
        scanner.launch(ScanOptions().setCaptureActivity(ChineseScannerActivity::class.java)
            .setDesiredBarcodeFormats(ScanOptions.QR_CODE)
            .setPrompt("把电脑上的配对码放进框里").setBeepEnabled(false).setOrientationLocked(true))
    }

    private fun queryOpenApps(mime: String, uri: String? = null): List<Pair<String, String>> {
        val view = Intent(Intent.ACTION_VIEW).setDataAndType(
            Uri.parse(uri ?: "content://media/external/file"), mime)
        return runCatching {
            packageManager.queryIntentActivities(view, PackageManager.MATCH_DEFAULT_ONLY)
                .mapNotNull { entry ->
                    val info = entry.activityInfo?.applicationInfo ?: return@mapNotNull null
                    if (info.packageName == packageName) return@mapNotNull null
                    info.packageName to info.loadLabel(packageManager).toString().ifBlank { info.packageName }
                }.distinctBy { it.first }.sortedWith(compareBy(String.CASE_INSENSITIVE_ORDER) { it.second })
        }.getOrDefault(emptyList())
    }

    private fun openMedia(uri: String, mime: String, category: OpenCategory, forceChooser: Boolean = false,
        chosenPackage: String? = null) {
        val file = Uri.parse(uri)
        val view = Intent(Intent.ACTION_VIEW).setDataAndType(file, mime).apply {
            clipData = ClipData.newRawUri("成品", file)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }
        val settings = model.app.repo.settings.value
        val mode = settings["openMode"]
        val chooser = forceChooser || chosenPackage == null && mode == "chooser"
        val target = chosenPackage ?: settings[category.settingsKey]?.takeIf { mode == "custom" && it.isNotBlank() }
        if (!chooser && target != null) {
            if (runCatching { startActivity(Intent(view).setPackage(target)) }.isSuccess) return
            model.message = "指定应用暂时无法打开此文件，请选择其他应用。"
        }
        runCatching {
            startActivity(if (chooser || target != null) Intent.createChooser(view, "选择打开方式") else view)
        }.onFailure { model.message = "系统暂时打不开这个文件，请确认文件还在，并安装能打开它的应用。" }
    }

    private fun assetDirectory(asset: LocalAsset): DirectoryTarget {
        val file = Uri.parse(asset.uri)
        if (DocumentsContract.isTreeUri(file)) {
            val parent = asset.folderUri ?: runCatching {
                val treeId = DocumentsContract.getTreeDocumentId(file)
                val parentId = if (file.authority == "com.android.externalstorage.documents") {
                    val documentId = DocumentsContract.getDocumentId(file)
                    documentId.substringBeforeLast('/', "").ifBlank { treeId }
                        .takeIf { it == treeId || it.startsWith(treeId.trimEnd(':', '/') +
                            if (treeId.endsWith(':')) ":" else "/") }
                } else DocumentsContract.findDocumentPath(contentResolver, file)?.path?.dropLast(1)?.lastOrNull()
                parentId?.let { DocumentsContract.buildDocumentUriUsingTree(file, it).toString() }
            }.getOrNull()
            return DirectoryTarget(asset.displayFolder ?: parent ?: asset.uri, parent)
        }
        val relative = runCatching {
            contentResolver.query(file, arrayOf(MediaStore.MediaColumns.RELATIVE_PATH), null, null, null)
                ?.use { if (it.moveToFirst()) it.getString(0)?.trimEnd('/') else null }
        }.getOrNull()?.takeIf { it.isNotBlank() } ?: asset.displayFolder
        return DirectoryTarget(relative ?: asset.uri, relative)
    }

    private fun openDirectory(target: DirectoryTarget) {
        val opened = runCatching {
            val path = target.path ?: return@runCatching false
            val tree = Uri.parse(path)
            val saf = DocumentsContract.isTreeUri(tree)
            val folder = when {
                !saf -> DocumentsContract.buildDocumentUri("com.android.externalstorage.documents",
                    "primary:" + path.trim('/'))
                "document" in tree.pathSegments -> tree
                else -> DocumentsContract.buildDocumentUriUsingTree(tree, DocumentsContract.getTreeDocumentId(tree))
            }
            val view = Intent(Intent.ACTION_VIEW).setDataAndType(folder, DocumentsContract.Document.MIME_TYPE_DIR)
            if (saf) view.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
            startActivity(view)
            true
        }.getOrDefault(false)
        if (opened) return
        if (runCatching { startActivity(Intent(DownloadManager.ACTION_VIEW_DOWNLOADS)) }.isSuccess) {
            model.message = "已打开系统下载列表。目标目录：${target.displayPath}"
        } else directoryFallback = target.displayPath
    }

    private fun askForNotifications(startMedia: Boolean) {
        if (startMedia) startMediaAfterNotification = true
        if (explainNotifications) return
        val prefs = getPreferences(MODE_PRIVATE)
        if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED &&
            !prefs.getBoolean("shownNotificationExplanation", false)) {
            prefs.edit().putBoolean("shownNotificationExplanation", true).apply()
            explainNotifications = true
        } else finishNotificationPrompt()
    }

    private fun finishNotificationPrompt() {
        explainNotifications = false
        if (startMediaAfterNotification) {
            startMediaAfterNotification = false
            startQueue()
        }
    }

    private fun startQueue() {
        runCatching { MediaTaskService.start(this) }.onFailure {
            model.message = "任务已排队，请回到队列并点「开始处理」。"
        }
    }

    private companion object {
        val torrentMimeTypes = arrayOf("application/x-bittorrent", "application/bittorrent")
    }
}
