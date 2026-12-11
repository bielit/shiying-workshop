package cn.shiying.workshop

import android.app.Application
import android.net.Uri
import android.os.Environment
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.lifecycle.AndroidViewModel
import cn.shiying.workshop.data.EnqueueItem
import cn.shiying.workshop.data.LocalJob
import cn.shiying.workshop.data.ParseHistory
import cn.shiying.workshop.engine.ProxySettings
import cn.shiying.workshop.lan.PairOffer
import cn.shiying.workshop.lan.RemoteAsset
import cn.shiying.workshop.lan.RemoteJob
import cn.shiying.workshop.lan.SubmissionEnvelope
import cn.shiying.workshop.lan.SubmitRequest
import cn.shiying.workshop.torrent.MAX_TORRENT_BYTES
import cn.shiying.workshop.torrent.TorrentAssetFile
import cn.shiying.workshop.torrent.TorrentDiagnosisReport
import cn.shiying.workshop.torrent.TorrentFileEntry
import cn.shiying.workshop.torrent.TorrentPreferences
import cn.shiying.workshop.torrent.readBounded
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.flow.collect
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.io.File

enum class Page(val label: String) {
    Home("首页"), Convert("转换"), Queue("队列"), Library("成品"), Settings("设置"), Preview("选择要保存的内容")
}

class WorkshopViewModel(application: Application) : AndroidViewModel(application) {
    val app = application as WorkshopApp
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    var page by mutableStateOf(Page.Home)
    var input by mutableStateOf("")
    var treePick by mutableStateOf<SavedDownloadPath?>(null)
    var clipboardLink by mutableStateOf<String?>(null)
        private set
    private var lastClipboardLink: String? = null
    var filePreview by mutableStateOf<FilePreview?>(null)
        private set
    private var pendingViewUrl: String? = null
    var preview by mutableStateOf(emptyList<PreviewMedia>())
        private set
    var previewWarnings by mutableStateOf(emptyList<String>())
        private set
    var busy by mutableStateOf(false)
        private set
    var message by mutableStateOf<String?>(null)
    var homeError by mutableStateOf<String?>(null)
        private set
    var homeDiagnostic by mutableStateOf<Diagnostic?>(null)
        private set
    val recentDiagnostic = app.repo.recentDiagnostic
    val history = app.repo.history
    var queueSection by mutableStateOf(QueueSection.Downloads)
    val torrentTasks = app.torrents.tasks
    val torrentCollections = app.torrents.collections
    val torrentStats = app.torrents.liveStats
    val torrentPrefs = app.torrents.preferences
    val torrentNotice = app.torrents.notice
    var activeTorrentSheetId by mutableStateOf<String?>(null)
        private set
    var torrentRetryEpoch by mutableStateOf(0)
        private set
    var torrentDiagnosis by mutableStateOf<TorrentDiagnosisReport?>(null)
        private set
    var torrentDiagnosing by mutableStateOf(false)
        private set
    var torrentTrackersRefreshing by mutableStateOf(false)
        private set
    var torrentPrefsSaving by mutableStateOf(false)
        private set
    var settingsJumpTorrentEpoch by mutableStateOf(0)
        private set
    var expandedCollectionId by mutableStateOf<String?>(null)
    var torrentCollectionTarget by mutableStateOf<String?>(null)
        private set
    var askTorrentNotifications by mutableStateOf(false)
    private val torrentCommands = mutableStateMapOf<String, Unit>()
    var librarySection by mutableStateOf("media")
    var librarySearch by mutableStateOf("")
    var libraryTarget by mutableStateOf<String?>(null)
        private set
    var libraryJump by mutableStateOf(0)
        private set
    var convertInputs by mutableStateOf(emptyList<ConvertInput>())
        private set
    var inspectingMedia by mutableStateOf(false)
        private set
    var conversionPreset by mutableStateOf("mp4_hd")
    val conversionFields = mutableStateMapOf<String, String>()
    var conversionEdit by mutableStateOf(false)
    var conversionEndByTime by mutableStateOf(false)
    var startQueue by mutableStateOf(false)
    var parserVersion by mutableStateOf<String?>(null)
        private set
    var testMessage by mutableStateOf<String?>(null)
        private set
    var checkingUpdate by mutableStateOf(false)
        private set
    var updateResult by mutableStateOf<UpdateCheckResult?>(null)
        private set
    var updateError by mutableStateOf<String?>(null)
        private set
    var remoteJobs by mutableStateOf(emptyList<RemoteJob>())
        private set
    var pending by mutableStateOf(emptyList<String>())
        private set
    var remoteIssue by mutableStateOf<String?>(null)
        private set
    var remoteAssets by mutableStateOf(emptyList<RemoteAsset>())
        private set
    var nextAssets by mutableStateOf<String?>(null)
        private set
    var assetsLoaded by mutableStateOf(false)
        private set
    private var previewJob: Job? = null
    private var parseGeneration = 0
    private var remoteEpoch by mutableStateOf(0)
    private var assetDevice: String? = null

    fun detectClipboard(text: String) {
        if (page != Page.Home || app.repo.settings.value["clipboardDetect"] == "false") return
        val link = extractMagnetLink(text) ?: directDownloadUrl(text) ?: extractLinks(text).firstOrNull()?.selectedUrl ?: return
        if (link != lastClipboardLink) {
            lastClipboardLink = link
            clipboardLink = link
        }
    }

    fun useClipboard(download: Boolean?) {
        val link = clipboardLink
        clipboardLink = null
        if (link != null && download != null) {
            input = link
            when {
                startsWithMagnet(link) -> addMagnet(link)
                download -> probeFile(link)
                else -> parse()
            }
        }
    }

    fun addMagnet(uri: String) {
        closeFilePreview()
        clearHomeError()
        scope.launch {
            val id = torrentRequest("无法添加磁力链接，请检查链接后重试。") {
                app.torrents.addMagnet(extractMagnetLink(uri) ?: uri.trim())
            } ?: return@launch
            openTorrentSheet(id)
            askTorrentNotifications = true
        }
    }

    fun addTorrentUri(uri: Uri) {
        closeFilePreview()
        clearHomeError()
        scope.launch {
            val id = torrentRequest("无法读取种子文件，请确认文件有效、可读取且不超过 8 MB。") {
                val bytes = withContext(Dispatchers.IO) {
                    require(uri.scheme in setOf("content", "file"))
                    if (uri.scheme == "file") {
                        val path = File(checkNotNull(uri.path)).canonicalFile.toPath()
                        @Suppress("DEPRECATION")
                        val shared = Environment.getExternalStorageDirectory().canonicalFile.toPath()
                        require(path.startsWith(shared) && !path.startsWith(shared.resolve("Android")))
                    }
                    checkNotNull(app.contentResolver.openInputStream(uri)).use { it.readBounded(MAX_TORRENT_BYTES) }
                }
                try {
                    app.torrents.addTorrentBytes(bytes, uri.lastPathSegment.orEmpty())
                } catch (_: WorkshopException) {
                    throw WorkshopException("这个种子文件无效或暂不支持，请从原处重新获取。")
                }
            } ?: return@launch
            openTorrentSheet(id)
        }
    }

    fun openTorrentSheet(taskId: String) { activeTorrentSheetId = taskId }

    fun closeTorrentSheet() { activeTorrentSheetId = null }

    fun torrentCommandPending(taskId: String): Boolean = torrentCommands.containsKey(taskId)

    fun confirmTorrentSelection(taskId: String, selectedIndices: Set<Int>, destination: DownloadDestination?,
        sequential: Boolean) = launchTorrentTask(taskId, "无法开始下载，请检查所选文件和保存位置。") {
        app.torrents.confirmSelection(taskId, selectedIndices, destination, sequential)
        if (activeTorrentSheetId == taskId) closeTorrentSheet()
        queueSection = QueueSection.Torrents
        page = Page.Queue
        message = "已开始下载"
        askTorrentNotifications = true
    }

    fun torrentAction(taskId: String, action: String) {
        val fallback = when (action) {
            "retry_metadata" -> "暂时无法重新读取清单，请查看任务当前状态。"
            "retry_publish" -> "暂时无法重新保存，请检查保存位置和剩余空间。"
            "resume" -> "暂时无法继续，请检查是否已有相同任务在队列中。"
            else -> "暂时无法完成操作，请查看任务当前状态后重试。"
        }
        launchTorrentTask(taskId, fallback) {
            when (action) {
                "pause" -> app.torrents.pause(taskId)
                "resume" -> app.torrents.resume(taskId)
                "retry_metadata" -> {
                    app.torrents.retryMetadata(taskId)
                    torrentRetryEpoch++
                }
                "retry_publish" -> app.torrents.retryPublish(taskId)
                "stop_seed" -> app.torrents.stopSeed(taskId)
                "cancel" -> app.torrents.cancel(taskId)
                "delete" -> app.torrents.delete(taskId)
                else -> error("Unknown torrent action")
            }
            if (action in setOf("cancel", "delete") && activeTorrentSheetId == taskId) closeTorrentSheet()
            if (action in setOf("resume", "retry_metadata", "retry_publish")) askTorrentNotifications = true
        }
    }

    suspend fun loadTorrentFiles(taskId: String): List<TorrentFileEntry>? =
        torrentRequest("暂时无法读取文件清单，请重试。") { app.torrents.listFiles(taskId) }

    suspend fun loadCollectionFiles(collectionId: String): List<TorrentAssetFile>? =
        torrentRequest("暂时无法读取合集文件，请重试。") { app.torrents.collectionFiles(collectionId) }

    fun saveTorrentPreferences(prefs: TorrentPreferences) {
        if (torrentPrefsSaving || torrentTrackersRefreshing) return
        torrentPrefsSaving = true
        scope.launch {
            try {
                torrentRequest("磁力设置未能保存，请检查填写内容后重试。") {
                    app.torrents.updatePreferences(prefs)
                    torrentDiagnosis = null
                    message = "磁力设置已保存"
                }
            } finally {
                torrentPrefsSaving = false
            }
        }
    }

    fun refreshTorrentTrackers() {
        if (torrentTrackersRefreshing || torrentPrefsSaving) return
        torrentTrackersRefreshing = true
        scope.launch {
            try {
                torrentRequest("暂时无法更新加速节点，请检查网络后重试。") {
                    val count = app.torrents.refreshTrackers().size
                    message = "已更新 $count 个加速节点"
                }
            } finally {
                torrentTrackersRefreshing = false
            }
        }
    }

    fun runTorrentDiagnosis() {
        if (torrentDiagnosing || torrentPrefsSaving) return
        torrentDiagnosing = true
        torrentDiagnosis = null
        scope.launch {
            try {
                torrentDiagnosis = torrentRequest("网络体检未能完成，请稍后再试。") { app.torrents.diagnoseNetwork() }
            } finally {
                torrentDiagnosing = false
            }
        }
    }

    fun openTorrentSettings() {
        closeTorrentSheet()
        settingsJumpTorrentEpoch++
        page = Page.Settings
    }

    fun openTorrentCollection(collectionId: String) {
        consumeLibraryTarget()
        librarySearch = ""
        expandedCollectionId = collectionId
        torrentCollectionTarget = collectionId
        librarySection = "torrent"
        libraryJump++
        page = Page.Library
    }

    fun consumeTorrentCollectionTarget() { torrentCollectionTarget = null }

    private fun launchTorrentTask(taskId: String, fallback: String, block: suspend () -> Unit) {
        if (torrentCommands.containsKey(taskId)) return
        torrentCommands[taskId] = Unit
        scope.launch {
            try {
                torrentRequest(fallback, block)
            } finally {
                torrentCommands.remove(taskId)
            }
        }
    }

    private suspend fun <T> torrentRequest(fallback: String, block: suspend () -> T): T? = try {
        app.ready.await()
        block()
    } catch (cancelled: CancellationException) {
        throw cancelled
    } catch (error: WorkshopException) {
        message = error.message ?: fallback
        null
    } catch (_: Exception) {
        message = fallback
        null
    }

    fun closeFilePreview() {
        filePreview = null
    }

    fun receiveView(url: String) {
        input = url
        page = Page.Home
        clipboardLink = null
        pendingViewUrl = url
        consumeView()
    }

    fun consumeView() {
        if (busy) return
        val url = pendingViewUrl ?: return
        pendingViewUrl = null
        probeFile(url)
    }

    fun probeFile(value: String = input) {
        if (startsWithMagnet(value)) {
            addMagnet(value)
            return
        }
        if (busy) return
        val url = directDownloadUrl(value)
        if (url == null) {
            homeError = "请粘贴一条完整的文件直链。"
            homeDiagnostic = null
            return
        }
        closeFilePreview()
        homeError = null
        homeDiagnostic = null
        val fallback = "暂时没能检查这个直链，请检查网络或原链接。"
        run(fallback, {
            try {
                app.probeFile(url).also { app.repo.recordProbe(url, it.filename, "probe_file") }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                val diagnostic = app.recordProbeFailure(url, "probe_file", e, fallback)
                throw WorkshopException(app.failure(e, fallback), diagnostic = diagnostic, cause = e)
            }
        }, onError = { e ->
            homeError = app.failure(e, fallback)
            homeDiagnostic = (e as? WorkshopException)?.diagnostic
        }) {
            filePreview = it
            page = Page.Home
        }
    }

    fun downloadFile(preview: FilePreview, threads: Int, overrideId: String?) =
        run("任务未加入队列，请检查下载路径。", {
            val settings = app.repo.settings.value
            val destination = resolveFileDestination(preview.filename, settings, overrideId)
            val options = JSONObject().put("filename", preview.filename)
                .put("threads", if (preview.parallel) threads.coerceIn(1, 8) else 1)
                .put("retries", downloadRetries(settings)).put("fileDestination", destination.toJson())
            app.repo.enqueue(listOf(EnqueueItem(preview.filename, "file", options, preview.url)))
        }) {
            closeFilePreview()
            input = ""
            startQueue = true
            queueSection = QueueSection.Downloads
            page = Page.Queue
        }

    fun fileSettings(vararg values: Pair<String, String>) =
        run("保存下载设置失败，请重试。", { app.repo.settings(values.toMap()) }) { }

    fun setAppearance(mode: String) =
        run("没能保存主题，请重试。", { app.repo.settings(mapOf("appearance" to mode)) }) { }

    fun removeFileHistory(id: String) =
        run("没能移除下载记录，请重试。", { app.repo.removeFileHistory(id) }) { }

    fun receiveShare(text: String) {
        extractMagnetLink(text)?.let {
            addMagnet(it)
            return
        }
        input = text
        homeError = null
        homeDiagnostic = null
        page = Page.Home
        val url = directDownloadUrl(text) ?: extractLinks(text).singleOrNull()?.selectedUrl
        if (url != null && looksLikeDirectDownload(url)) receiveView(url) else parse()
    }

    fun parse(override: List<SourceLink>? = null) {
        if (override == null && startsWithMagnet(input)) {
            addMagnet(input)
            return
        }
        if (busy && previewJob?.isActive != true) return
        val generation = ++parseGeneration
        previewJob?.cancel()
        closeFilePreview()
        clearHomeError()
        val sources = override ?: extractLinks(input)
        if (sources.isEmpty()) {
            busy = false
            homeError = "没找到网页链接，请粘贴完整的网址。"
            homeDiagnostic = null
            return
        }
        busy = true
        previewJob = scope.launch {
            val rows = mutableListOf<PreviewMedia>()
            val issues = mutableListOf<String>()
            var diagnostic: Diagnostic? = null
            try {
                withContext(Dispatchers.IO) {
                    app.ready.await()
                    for (source in sources) {
                        try {
                            rows += app.probe(source)
                        } catch (e: CancellationException) {
                            throw e
                        } catch (e: Exception) {
                            val host = visibleLink(source.url)
                            val fallback = "暂时没能解析，请检查网络或链接。"
                            val failure = app.failure(e, fallback)
                            issues += "$host：$failure"
                            diagnostic = app.recordProbeFailure(source.selectedUrl, "probe_url", e, fallback)
                        }
                    }
                }
                if (generation != parseGeneration) return@launch
                if (rows.isEmpty()) {
                    homeError = issues.joinToString("\n").ifBlank { "没找到能保存的视频或音频。" }
                    homeDiagnostic = diagnostic
                    page = Page.Home
                } else {
                    showPreview(rows, issues)
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                if (generation == parseGeneration) {
                    homeError = app.failure(e, "暂时没能解析，请稍后重试。")
                    homeDiagnostic = (e as? WorkshopException)?.diagnostic
                    page = Page.Home
                }
            } finally {
                if (generation == parseGeneration) busy = false
            }
        }
    }

    private fun clearHomeError() {
        homeError = null
        homeDiagnostic = null
    }

    private fun showPreview(rows: List<PreviewMedia>, warnings: List<String> = emptyList()) {
        clearHomeError()
        preview = rows
        previewWarnings = warnings
        page = Page.Preview
    }

    fun reopenParse(record: ParseHistory) {
        if (busy) return
        clearHomeError()
        closeFilePreview()
        if (record.kind == "probe_url" && record.state == "completed") {
            run("这条解析记录暂时打不开。", { app.repo.parsedMedia(record.id) }) { rows ->
                if (rows.isEmpty()) message = "这条解析记录已移除。"
                else showPreview(rows)
            }
        } else {
            run("这条记录暂时打不开。", { app.repo.parseLink(record) }) { url ->
                input = url
                page = Page.Home
                if (record.kind == "probe_file") probeFile(url) else parse()
            }
        }
    }

    fun removeParse(id: String? = null) =
        run("没能移除历史解析，请重试。", { app.repo.removeParse(id) }) { }

    fun importMedia(uris: List<Uri>, knownName: String? = null) {
        if (inspectingMedia || busy || uris.isEmpty()) return
        page = Page.Convert
        inspectingMedia = true
        scope.launch {
            try {
                app.ready.await()
                for (uri in uris.distinct()) {
                    val row = withContext(Dispatchers.IO) { inspectInput(uri, knownName) }
                    convertInputs = convertInputs + row
                }
            } finally {
                inspectingMedia = false
            }
        }
    }

    private suspend fun inspectInput(uri: Uri, knownName: String?): ConvertInput {
        val context = currentCoroutineContext()
        var name = knownName ?: "本机文件"
        var staged: File? = null
        var size: Long? = null
        try {
            if (knownName == null) name = app.publisher.inputName(uri)
            val file = app.publisher.stage(uri, name) { context.ensureActive() }
            staged = file
            size = file.length()
            val info = inspectLocalMedia(app.installer, file, name)
            if (info.kind == LocalMediaKind.Unsupported) {
                app.publisher.discardInput(file.path)
                return ConvertInput(newId(), name, size, null, info)
            }
            val extension = info.format?.extension
            if (extension != null && extension != file.extension) {
                val renamed = File(file.parentFile, file.nameWithoutExtension + "." + extension)
                if (!file.renameTo(renamed)) throw WorkshopException("无法整理临时文件，请重新选择。")
                staged = renamed
            }
            return ConvertInput(newId(), name, size, staged, info)
        } catch (e: CancellationException) {
            app.publisher.discardInput(staged?.path)
            throw e
        } catch (e: Exception) {
            app.publisher.discardInput(staged?.path)
            return ConvertInput(newId(), name, size, null, LocalMediaInfo(LocalMediaKind.Unsupported,
                reason = app.failure(e, "打不开这个文件，请检查读取权限或文件是否损坏。")))
        }
    }

    fun setConvertSelection(id: String, selected: Boolean) {
        convertInputs = convertInputs.map {
            if (it.id == id && it.info.kind != LocalMediaKind.Unsupported) it.copy(selected = selected) else it
        }
    }

    fun setConvertPreset(id: String?, preset: String) {
        convertInputs = convertInputs.map {
            val target = if (id == null) it.info.kind == LocalMediaKind.Video else it.id == id
            if (target && it.preset != preset && it.info.allows(preset)) it.copy(preset = preset, advanced = emptyMap()) else it
        }
    }

    fun setConvertField(id: String, field: String, value: String?) {
        convertInputs = convertInputs.map { input ->
            if (input.id != id) input
            else input.copy(advanced = if (value == null) input.advanced - field else input.advanced + (field to value))
        }
    }

    fun removeConvertInputs(id: String? = null) {
        if (busy) return
        val removed = convertInputs.filter { if (id == null) it.info.kind == LocalMediaKind.Unsupported else it.id == id }
        convertInputs = convertInputs - removed.toSet()
        scope.launch(Dispatchers.IO) { removed.forEach { app.publisher.discardInput(it.file?.path) } }
    }

    fun enqueueConversion() {
        if (inspectingMedia) return
        val selected = convertInputs.filter { it.selected && it.info.allows(it.preset) }
        if (selected.isEmpty()) return
        run("转换任务未能加入队列，请重试。", {
            app.repo.enqueue(selected.map { row ->
                val preset = app.presets.first { it.id == row.preset }
                val advanced = try {
                    preset.readAdvanced(row.advanced)
                } catch (e: WorkshopException) {
                    throw WorkshopException("${row.name}：${e.message}")
                }
                val options = JSONObject().put("input", checkNotNull(row.file).path).put("filename", row.name)
                    .put("presetId", row.preset).put("advanced", JSONObject(advanced))
                    .put("audioOnly", row.info.kind == LocalMediaKind.Audio)
                EnqueueItem(row.name, "local", options)
            })
        }) {
            convertInputs = convertInputs - selected.toSet()
            queueSection = QueueSection.Downloads
            page = Page.Queue
            startQueue = true
            message = "已添加 ${selected.size} 项转换任务。"
        }
    }

    fun enqueue(media: List<Pair<PreviewMedia, TrackChoice>>, preset: Preset,
        fields: Map<String, String>, computer: Boolean) = run("添加任务失败，请重试。", {
        if (media.isEmpty()) throw WorkshopException("请至少勾选一项。")
        val advanced = preset.readAdvanced(fields)
        if (computer) {
            val chosen = media.groupBy { it.first.source }
            val all = preview.groupBy { it.source }
            val byTracks = linkedMapOf<Pair<String, String>, MutableList<String>>()
            for ((source, items) in chosen) {
                if (source == null) throw WorkshopException("本机文件请用手机处理。")
                val isXPost = source.xPost && source.url.startsWith("https://x.com/i/web/status/")
                if (!isXPost && items.size != all[source]?.size) {
                    throw WorkshopException("这个网页只能整条交给电脑。单独保存其中一项时请选择手机处理。")
                }
                val options = items.map { (item, choice) ->
                    val quality = if (choice.video == item.videoId) "best" else choice.video ?: "best"
                    val audio = if (choice.audio == item.audioId) "original" else choice.audio
                        ?: throw WorkshopException("静音选项请用手机处理。")
                    quality to audio
                }
                if (!isXPost && options.distinct().size != 1) {
                    throw WorkshopException("同一个网页交给电脑时，请统一清晰度和音轨。")
                }
                items.forEachIndexed { index, (item, _) ->
                    val child = item.details.number("index")?.takeIf { it > 0 }
                    val url = if (isXPost && child != null) source.url + "/video/$child" else source.selectedUrl
                    byTracks.getOrPut(options[index]) { mutableListOf() }.add(url)
                }
            }
            val requests = byTracks.flatMap { (tracks, urls) ->
                urls.distinct().chunked(100).map { SubmitRequest(it, preset.id, tracks.first, tracks.second, advanced = advanced) }
            }
            app.submit(requests)
        } else {
            val details = JSONObject().apply { advanced.forEach { (key, value) -> put(key, value) } }
            app.enqueueOnPhone(media, preset.id, details)
        }
    }) {
        queueSection = QueueSection.Downloads
        page = Page.Queue
        if (computer) remoteEpoch++ else startQueue = true
        message = if (computer) "已交给电脑处理。" else "已加入手机队列。"
    }

    fun saveAsset(asset: RemoteAsset) = run("没能添加这件成品，请重试。", {
        val session = app.pairSession() ?: throw WorkshopException("请先连接电脑。")
        app.enqueueTransfer(session.deviceId, asset)
    }) {
        startQueue = true
        page = Page.Queue
        message = "已加入手机保存队列。"
    }

    fun localAction(job: LocalJob, action: String) = run("任务状态没能更新，请重试。", {
        if (!app.repo.action(job.id, action)) throw WorkshopException("任务状态已变化，请刷新后再试。")
    }) { if (action == "resume" || action == "retry") startQueue = true }

    fun deleteJob(jobId: String, stopActive: () -> Unit) =
        run("任务未能移除，请重试。", { app.repo.deleteJob(jobId) }) { waiting ->
            if (waiting) stopActive()
        }

    fun clearFinishedJobs(section: QueueSection) = run("已结束任务未能清理，请重试。", {
        val removed = app.repo.clearFinishedJobs(section)
        if (section == QueueSection.Parses) {
            val count = history.value.size
            app.repo.removeParse(null)
            removed + count
        } else removed
    }) {
        if (it > 0) message = "已清理 $it 条记录。"
    }

    fun showSavedAsset(job: LocalJob) {
        val owner = job.options.text("owner") ?: job.id
        val saved = app.repo.assets.value.firstOrNull { it.owner == owner } ?: return
        librarySection = saved.category
        librarySearch = ""
        libraryTarget = saved.id
        libraryJump++
        page = Page.Library
    }

    fun consumeLibraryTarget() { libraryTarget = null }

    fun setOpenMode(mode: String) =
        run("默认打开方式未能保存，请重试。", { app.repo.settings(mapOf("openMode" to mode)) }) {}

    fun setOpenApp(category: OpenCategory, appChoice: Pair<String, String>?, makeDefault: Boolean = false) =
        run("默认应用未能保存，请重试。", { app.repo.setOpenApp(category, appChoice, makeDefault) }) {}

    fun remoteAction(job: RemoteJob, action: String) = run("电脑上的任务没能更新，请重试。", {
        val session = app.pairSession() ?: throw WorkshopException("请先连接电脑。")
        app.lan.action(session, job.id, action)
    }) { remoteEpoch++ }

    fun retrySubmission(id: String) = run("没能把任务交给电脑，请再试一次。",
        { app.retrySubmission(id) }) { remoteEpoch++; message = "已交给电脑处理。" }

    fun pair(offer: () -> PairOffer) = run("连不上电脑，请检查地址和无线网。", { app.pair(offer()) }) {
        resetRemote()
        message = "电脑已连接。"
    }

    fun disconnect() = run("没能断开电脑，请重试。", { app.disconnect() }) {
        resetRemote()
        message = "已断开电脑。"
    }

    private fun resetRemote() {
        remoteJobs = emptyList()
        pending = emptyList()
        remoteIssue = null
        remoteAssets = emptyList()
        assetsLoaded = false
        nextAssets = null
        assetDevice = null
        remoteEpoch++
    }

    fun loadAssets(next: Boolean) = run("电脑成品库暂时打不开，请稍后重试。", {
        val session = app.pairSession() ?: throw WorkshopException("请先在设置里连接电脑。")
        val more = next && assetDevice == session.deviceId
        Triple(session.deviceId, more, app.lan.assets(session, if (more) nextAssets else null))
    }) { (device, more, result) ->
        assetDevice = device
        remoteAssets = if (more) (remoteAssets + result.items).distinctBy { it.id } else result.items
        nextAssets = result.next
        assetsLoaded = true
    }

    suspend fun observeComputer(device: String?, epoch: Int) {
        if (device.isNullOrBlank()) {
            remoteJobs = emptyList()
            pending = emptyList()
            return
        }
        var cursor = 0L
        var known = emptyList<RemoteJob>()
        var wait = 1000L
        while (epoch == remoteEpoch && app.repo.settings.value["pairDevice"] == device) {
            try {
                val session = withContext(Dispatchers.IO) { app.ready.await(); app.pairSession() } ?: return
                suspend fun snapshot() {
                    val (entries, jobs) = withContext(Dispatchers.IO) {
                        val entries = app.repo.submissions(device)
                        entries to entries.mapNotNull { it.batchId }.flatMap { app.lan.jobs(session, it) }
                    }
                    pending = entries.filter { it.batchId == null }.map { it.id }
                    known = jobs
                    remoteJobs = jobs
                }
                snapshot()
                remoteIssue = null
                app.lan.events(session, cursor).collect { event ->
                    wait = 1000L
                    if (event.reset) snapshot()
                    val patch = event.data
                    if (patch != null) {
                        val id = patch.optString("jobId")
                        val at = known.indexOfFirst { it.id == id }
                        if (at < 0) snapshot()
                        else {
                            val current = known[at]
                            if (patch.optInt("attempt", 0) >= current.data.optInt("attempt", 0)) {
                                val data = JSONObject(current.data.toString())
                                patch.keys().forEach { key -> data.put(key, patch.get(key)) }
                                known = known.toMutableList().apply { set(at, RemoteJob.read(data)) }
                                remoteJobs = known
                            }
                        }
                        event.id?.let { cursor = it }
                    }
                }
                delay(wait)
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                remoteIssue = app.failure(e, "电脑的任务进度暂时连不上。")
                if ((e as? WorkshopException)?.code == "UNAUTHORIZED") return
                delay(wait)
                wait = (wait * 2).coerceAtMost(15000)
            }
        }
    }

    fun syncEpoch(): Int = remoteEpoch
    fun refreshComputer() { remoteEpoch++ }
    fun destination(downloads: Boolean) = run("保存位置没改成功，请重试。", {
        app.repo.settings(mapOf("destination" to if (downloads) "downloads" else "gallery"))
    }) { message = if (downloads) "新成品将保存到下载目录。" else "新成品将保存到相册或音乐目录。" }

    fun setProxy(manual: Boolean, address: String, user: String, password: String) =
        run("没能保存代理设置，请检查填写的内容。",
            { app.setProxy(manual, address, user, password) }) { message = "代理设置已保存。" }

    fun testConnection() {
        testMessage = null
        run("这次没能连上 X，请检查网络和代理。", { app.testX() }) {
            val median = it.number("medianMs")
            val statuses = it.optJSONArray("statuses")?.values()?.filter { value -> value.toIntOrNull() != null }.orEmpty()
            testMessage = it.optString("message", "连接测试已结束。") +
                (median?.let { n -> " 中间一次用了 $n 毫秒。" } ?: "") +
                if (statuses.isEmpty()) "" else " 网站回复编号 " + statuses.joinToString("、") + "。"
        }
    }

    fun importCookies(uri: Uri, domains: String) =
        run("没能导入登录信息，请检查文件格式。", { app.importCookies(uri, domains) }) { count ->
            message = "已加密保存 $count 条登录信息。"
        }

    fun clearCookies() = run("没能清除登录信息，请重试。", { app.clearCookies() }) {
        message = "已清除应用保存的登录信息。"
    }

    fun loadVersion() {
        scope.launch {
            parserVersion = try {
                app.installer.version()
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                "读取失败"
            }
        }
    }

    fun checkUpdate() {
        if (checkingUpdate) return
        checkingUpdate = true
        updateError = null
        scope.launch {
            try {
                updateResult = withContext(Dispatchers.IO) { app.ready.await(); app.checkLatestRelease() }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                updateResult = null
                updateError = app.failure(e, "暂时无法连接更新服务器，请检查网络或代理设置，也可以直接打开项目主页查看。")
            } finally {
                checkingUpdate = false
            }
        }
    }

    fun updateParser(restore: Boolean) =
        run("解析器没能切换，请稍后再试。", { app.updateParser(restore) }) { version ->
            val unchanged = parserVersion == version
            parserVersion = version
            message = when {
                restore -> "已恢复内置版。"
                unchanged -> "当前已是可用的最新版。"
                else -> "解析器已更新到 $version。"
            }
        }

    private fun <T> run(fallback: String, work: suspend () -> T, onError: ((Exception) -> Unit)? = null,
        success: (T) -> Unit) {
        if (busy) return
        busy = true
        scope.launch {
            val result = try {
                withContext(Dispatchers.IO) { app.ready.await(); work() }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                if (onError == null) message = app.failure(e, fallback) else onError(e)
                remoteEpoch++
                return@launch
            } finally {
                busy = false
            }
            success(result)
        }
    }

    override fun onCleared() { scope.cancel(); super.onCleared() }
}
