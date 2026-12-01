package cn.shiying.workshop

import android.app.Application
import android.net.Uri
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.lifecycle.AndroidViewModel
import cn.shiying.workshop.data.EnqueueItem
import cn.shiying.workshop.data.LocalJob
import cn.shiying.workshop.engine.ProxySettings
import cn.shiying.workshop.lan.PairOffer
import cn.shiying.workshop.lan.RemoteAsset
import cn.shiying.workshop.lan.RemoteJob
import cn.shiying.workshop.lan.SubmissionEnvelope
import cn.shiying.workshop.lan.SubmitRequest
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.collect
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject

enum class Page(val label: String) {
    Home("首页"), Queue("队列"), Library("成品"), Settings("设置"), Preview("选择要保存的内容")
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
    var startQueue by mutableStateOf(false)
    var parserVersion by mutableStateOf<String?>(null)
        private set
    var testMessage by mutableStateOf<String?>(null)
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
    private var remoteEpoch by mutableStateOf(0)
    private var assetDevice: String? = null

    fun detectClipboard(text: String) {
        if (page != Page.Home || app.repo.settings.value["clipboardDetect"] == "false") return
        val link = directDownloadUrl(text) ?: extractLinks(text).firstOrNull()?.selectedUrl ?: return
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
            if (download) probeFile(link) else parse()
        }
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
        if (busy) return
        val url = directDownloadUrl(value)
        if (url == null) {
            homeError = "请粘贴一条完整的 HTTP 或 HTTPS 直链。"
            homeDiagnostic = null
            return
        }
        closeFilePreview()
        homeError = null
        homeDiagnostic = null
        run("暂时没能检查这个直链，请检查网络或原链接。", { app.probeFile(url) }) {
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
            page = Page.Queue
        }

    fun fileSettings(vararg values: Pair<String, String>) =
        run("保存下载设置失败，请重试。", { app.repo.settings(values.toMap()) }) { }

    fun removeFileHistory(id: String) =
        run("没能移除下载记录，请重试。", { app.repo.removeFileHistory(id) }) { }

    fun receiveShare(text: String) {
        input = text
        homeError = null
        homeDiagnostic = null
        page = Page.Home
        val url = directDownloadUrl(text) ?: extractLinks(text).singleOrNull()?.selectedUrl
        if (url != null && looksLikeDirectDownload(url)) receiveView(url) else parse()
    }

    fun parse(override: List<SourceLink>? = null) {
        closeFilePreview()
        val sources = override ?: extractLinks(input)
        if (sources.isEmpty()) {
            homeError = "没找到网页链接，请粘贴完整的网址。"
            homeDiagnostic = null
            return
        }
        if (busy && previewJob?.isActive != true) return
        previewJob?.cancel()
        busy = true
        homeError = null
        homeDiagnostic = null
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
                            val failure = app.failure(e, "暂时没能解析，请检查网络或链接。")
                            issues += "$host：$failure"
                            val details = (e as? WorkshopException)?.diagnostic ?: Diagnostic(
                                "extract", e.javaClass.simpleName, failure, host,
                                app.repo.settings.value["proxyMode"] ?: "system"
                            )
                            diagnostic = details
                            app.repo.recordDiagnostic(details)
                        }
                    }
                }
                if (rows.isEmpty()) {
                    homeError = issues.joinToString("\n").ifBlank { "没找到能保存的视频或音频。" }
                    homeDiagnostic = diagnostic
                    page = Page.Home
                } else {
                    preview = rows
                    previewWarnings = issues
                    page = Page.Preview
                }
            } finally { busy = false }
        }
    }

    fun reopenParse(id: String) = run("这条解析记录暂时打不开。", { app.repo.parsedMedia(id) }) { rows ->
        if (rows.isEmpty()) {
            message = "这条解析记录已移除。"
        } else {
            preview = rows
            previewWarnings = emptyList()
            page = Page.Preview
        }
    }

    fun removeParse(id: String? = null) =
        run("没能移除历史解析，请重试。", { app.repo.removeParse(id) }) { }

    fun importMedia(uris: List<Uri>, keepPermission: Boolean) = run("选中的文件暂时打不开，请换一个文件试试。", {
        val rows = mutableListOf<PreviewMedia>()
        val issues = mutableListOf<String>()
        for (uri in uris.distinct()) {
            try {
                val (name, file) = app.publisher.stage(uri, keepPermission)
                rows += PreviewMedia(newId(), name, localPath = file.path)
            } catch (e: Exception) {
                issues += app.failure(e, "有一个文件没能复制，可以重新选择。")
            }
        }
        if (rows.isEmpty()) throw WorkshopException(issues.firstOrNull() ?: "没有选中文件。")
        rows to issues
    }) { (rows, issues) ->
        preview = rows
        previewWarnings = issues
        page = Page.Preview
    }

    fun enqueue(media: List<Pair<PreviewMedia, TrackChoice>>, preset: Preset,
        fields: Map<String, String>, computer: Boolean) = run("添加任务失败，请重试。", {
        if (media.isEmpty()) throw WorkshopException("请至少勾选一项。")
        val advanced = preset.specs.mapNotNull { spec ->
            fields[spec.key]?.takeIf { it.isNotBlank() }?.let { spec.key to spec.read(it) }
        }.toMap()
        if ("endMs" in advanced && "durationMs" in advanced) {
            throw WorkshopException("结束时间和片段时长只能填一个。")
        }
        if (advanced["endMs"]?.let { it <= (advanced["startMs"] ?: 0L) } == true) {
            throw WorkshopException("结束时间要晚于开始时间。")
        }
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
            app.enqueueLocal(media, preset.id, details)
        }
    }) {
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

    fun clearFinishedJobs() = run("已结束任务未能清理，请重试。", { app.repo.clearFinishedJobs() }) {
        if (it > 0) message = "已清理 $it 项任务，已保存的文件会保留。"
    }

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

    private fun <T> run(fallback: String, work: suspend () -> T, success: (T) -> Unit) {
        if (busy) return
        busy = true
        scope.launch {
            try {
                val result = withContext(Dispatchers.IO) { app.ready.await(); work() }
                success(result)
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                message = app.failure(e, fallback)
                remoteEpoch++
            } finally {
                busy = false
            }
        }
    }

    override fun onCleared() { scope.cancel(); super.onCleared() }
}
