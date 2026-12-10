package cn.shiying.workshop

import android.app.Application
import android.net.Uri
import cn.shiying.workshop.data.EnqueueItem
import cn.shiying.workshop.data.LocalJob
import cn.shiying.workshop.data.MediaPublisher
import cn.shiying.workshop.data.SecretStore
import cn.shiying.workshop.data.TaskDb
import cn.shiying.workshop.data.TaskRepository
import cn.shiying.workshop.engine.ProxyResolver
import cn.shiying.workshop.engine.ProxySettings
import cn.shiying.workshop.engine.RuntimeInstaller
import cn.shiying.workshop.engine.WorkerProcess
import cn.shiying.workshop.lan.AssetTransfer
import cn.shiying.workshop.lan.PairAddress
import cn.shiying.workshop.lan.PairOffer
import cn.shiying.workshop.lan.PairSession
import cn.shiying.workshop.lan.PairingClient
import cn.shiying.workshop.lan.RemoteAsset
import cn.shiying.workshop.lan.SubmissionEnvelope
import cn.shiying.workshop.lan.SubmitRequest
import cn.shiying.workshop.torrent.TorrentCoordinator
import cn.shiying.workshop.torrent.TorrentRepository
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.async
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.nio.file.Files
import java.nio.file.LinkOption

class WorkshopApp : Application() {
    val secrets by lazy { SecretStore(this) }
    val taskDb by lazy { TaskDb(this) }
    val repo by lazy { TaskRepository(taskDb, secrets, ::discardJobWork) }
    val publisher by lazy { MediaPublisher(this, repo) }
    val proxies by lazy { ProxyResolver(this) }
    val torrents by lazy {
        TorrentCoordinator(this, TorrentRepository(taskDb, repo),
            { if (repo.settings.value["proxyMode"] == "manual") proxy() else null }, proxies::torrentStaticProxy)
    }
    val installer by lazy { RuntimeInstaller(this, proxies) }
    val worker by lazy { WorkerProcess(installer, proxies) }
    val lan = PairingClient()
    val transfers by lazy { AssetTransfer(lan, File(noBackupFilesDir, "shiying_transfers")) }
    val workDir by lazy { File(noBackupFilesDir, "shiying_jobs").apply { mkdirs() } }
    val engineGate = Mutex()
    private val lanGate = Mutex()
    private val previews = Mutex()
    private val io = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    val ready by lazy {
        io.async {
            repo.initialize()
            runCatching { publisher.recover() }
            torrents.initialize()
        }
    }
    val presets by lazy { loadPresets(assetJson("presets.v1.json")) }
    private val errors by lazy { assetJson("errors.zh-CN.json").getJSONObject("errors") }

    override fun onCreate() {
        super.onCreate()
        ready
    }

    private fun discardJobWork(job: LocalJob) {
        if (isUuid(job.id)) {
            val root = File(noBackupFilesDir.canonicalFile, "shiying_jobs")
            val directory = File(root, job.id).toPath()
            if (root.canonicalFile == root && Files.isDirectory(directory, LinkOption.NOFOLLOW_LINKS)) {
                Files.walk(directory).use { paths ->
                    paths.sorted(Comparator.reverseOrder()).forEach { Files.deleteIfExists(it) }
                }
            }
        }
        if (job.kind == "transfer") {
            val owner = job.options.optString("owner")
            if (repo.jobs.value.none { it.id != job.id && it.options.optString("owner") == owner }) {
                transfers.discardPartial(job.options.getString("deviceId"),
                    RemoteAsset.read(job.options.getJSONObject("asset")))
            }
        }
        if (job.kind == "local") publisher.discardInput(job.options.text("input"))
    }

    private fun assetJson(name: String) =
        assets.open("shiying_shared/contracts/$name").bufferedReader(Charsets.UTF_8).use { JSONObject(it.readText()) }

    fun errorLabel(code: String?): String? = code?.let { errors.optJSONObject(it)?.text("message") }
    fun failure(e: Throwable, fallback: String): String = if (e is WorkshopException) e.message ?: fallback else fallback

    fun proxy(settings: Map<String, String> = repo.settings.value): ProxySettings =
        if (settings["proxyMode"] == "manual") ProxySettings(settings["proxyAddress"].orEmpty(),
            settings["proxyUser"].orEmpty(), secrets.get("proxy-password").orEmpty()) else ProxySettings()

    fun setProxy(manual: Boolean, address: String, user: String, password: String) {
        if (manual) {
            ProxySettings(address, user, password).endpoint()
            if (password.isEmpty()) secrets.clear("proxy-password") else secrets.put("proxy-password", password)
        }
        repo.settings(mapOf("proxyMode" to if (manual) "manual" else "system",
            "proxyAddress" to address.trim(), "proxyUser" to user))
    }

    fun networkPayload(operation: String, url: String): JSONObject {
        val payload = JSONObject().put("operation", operation).put("url", url).put("proxy", proxy().workerPayload())
        val cookie = secrets.get("cookies")?.let { JSONObject(it) }
        if (cookie != null) {
            payload.put("cookieText", cookie.getString("value"))
            payload.put("cookieSites", cookie.getJSONArray("sites"))
        }
        return payload
    }

    suspend fun probe(link: SourceLink): List<PreviewMedia> = previews.withLock {
        val items = mutableListOf<PreviewMedia>()
        val request = networkPayload("probe_url", link.selectedUrl)
            .put("coverDir", File(cacheDir, "preview_covers").path)
        val result = worker.run(newId(), 1, request) { event ->
            if (event.type == "metadata") items += event.payload.items("items").map { item ->
                PreviewMedia(newId(), item.optString("title", "未命名媒体"), link, details = item)
            }
        }
        if (result.state != "completed" || items.isEmpty()) {
            throw WorkshopException("没找到能保存的视频或音频。", "NO_MEDIA")
        }
        repo.recordParse(link, items)
        items
    }

    suspend fun probeFile(url: String): FilePreview = previews.withLock {
        val result = worker.run(newId(), 1, networkPayload("probe_file", url))
        if (result.state != "completed") throw WorkshopException("直链检查提前结束了。")
        FilePreview(url, result.result.getString("filename"), result.result.number("sizeBytes"),
            result.result.optBoolean("supportsMultiThread"))
    }

    suspend fun testX(): JSONObject = previews.withLock {
        worker.run(newId(), 1, networkPayload("test_connection", "https://x.com/")).result
    }

    fun checkLatestRelease(): UpdateCheckResult = checkLatestRelease(BuildConfig.VERSION_NAME, proxy(), proxies)

    fun recordProbeFailure(url: String, kind: String, error: Exception, fallback: String): Diagnostic {
        val diagnostic = (error as? WorkshopException)?.diagnostic ?: Diagnostic(
            if (kind == "probe_file") "probe" else "extract", error.javaClass.simpleName, failure(error, fallback),
            visibleLink(url), repo.settings.value["proxyMode"] ?: "system"
        )
        repo.recordDiagnostic(diagnostic)
        repo.recordProbe(url, visibleLink(url), kind, failure(error, fallback), diagnostic)
        return diagnostic
    }

    fun importCookies(uri: Uri, domains: String): Int {
        val scopes = domains.lowercase().split(Regex("[,，\\s]+")).filter { it.isNotBlank() }.distinct()
        val domainSyntax = Regex("[a-z0-9-]+(?:\\.[a-z0-9-]+)+")
        if (scopes.isEmpty() || scopes.any { !domainSyntax.matches(it) }) {
            throw WorkshopException("请填写登录信息适用的网站域名。")
        }
        val bytes = contentResolver.openInputStream(uri)?.use { it.readNBytes(5 * 1024 * 1024 + 1) }
            ?: throw WorkshopException("打不开这个登录文件。")
        if (bytes.size > 5 * 1024 * 1024) throw WorkshopException("登录文件不能超过 5 MB。")
        val content = bytes.toString(Charsets.UTF_8).removePrefix("\uFEFF")
        val rows = content.lineSequence().iterator()
        if (!rows.hasNext() || rows.next().trim() !in setOf("# Netscape HTTP Cookie File", "# HTTP Cookie File")) {
            throw WorkshopException("请选择标准 Netscape 格式的登录文件。")
        }
        val effective = scopes.toMutableSet()
        if (effective.any { it == "x.com" || it == "twitter.com" }) effective += setOf("x.com", "twitter.com")
        var count = 0
        val filtered = StringBuilder("# Netscape HTTP Cookie File\n")
        rows.forEachRemaining { line ->
            if (line.isBlank() || (line.startsWith("#") && !line.startsWith("#HttpOnly_"))) return@forEachRemaining
            val values = line.removePrefix("#HttpOnly_").split('\t')
            if (values.size != 7) throw WorkshopException("登录文件有一行格式不对，请重新导出。")
            val (host, sub, path, secure, expiry) = values
            val bare = host.removePrefix(".").lowercase()
            val deadline = if (expiry.isEmpty()) 0L else expiry.toLongOrNull()
            val cookieName = values[5]
            if (!domainSyntax.matches(bare) || sub !in setOf("TRUE", "FALSE") || secure !in setOf("TRUE", "FALSE") ||
                host.startsWith(".") != (sub == "TRUE") || !path.startsWith("/") || deadline == null || deadline < 0 ||
                !cookieName.matches(Regex("[!#\\$%&'*+.^_0-9A-Za-z|~-]+")) ||
                (path + values[6]).any { it.isISOControl() || it == ';' }) {
                throw WorkshopException("登录文件有一行格式不对，请重新导出。")
            }
            if ((deadline == 0L || deadline > System.currentTimeMillis() / 1000) &&
                effective.any { bare == it || bare.endsWith(".$it") }) {
                count++
                filtered.appendLine(line)
            }
        }
        if (count == 0) throw WorkshopException("这个文件里没有适用于所填网站的有效登录信息。")
        secrets.put("cookies", JSONObject().put("value", filtered.toString()).put("sites", JSONArray(scopes)).toString())
        repo.settings(mapOf("cookieCount" to count.toString(), "cookieSites" to scopes.joinToString(", ")))
        return count
    }

    fun clearCookies() {
        secrets.clear("cookies")
        repo.settings(mapOf("cookieCount" to "0", "cookieSites" to ""))
    }

    suspend fun updateParser(restore: Boolean): String {
        if (!engineGate.tryLock()) throw WorkshopException("请等当前下载或转格式结束，再切换解析器。")
        try {
            return previews.withLock { if (restore) installer.restore() else installer.update(proxy()) }
        } finally { engineGate.unlock() }
    }

    fun pairSession(): PairSession? {
        val data = repo.settings.value
        val device = data["pairDevice"]?.takeIf { isUuid(it) } ?: return null
        val token = secrets.get("token-$device") ?: return null
        val address = PairAddress(data.getValue("pairHost"), data.getValue("pairPort").toInt())
        return PairSession(address, device, token, data["pairExpiry"].orEmpty())
    }

    suspend fun pair(offer: PairOffer) = lanGate.withLock {
        val old = pairSession()
        val session = lan.pair(offer)
        secrets.put("token-" + session.deviceId, session.token)
        repo.settings(mapOf("pairDevice" to session.deviceId, "pairHost" to session.address.host,
            "pairPort" to session.address.port.toString(), "pairExpiry" to session.expiresAt))
        if (old != null && old.deviceId != session.deviceId) secrets.clear("token-" + old.deviceId)
    }

    suspend fun disconnect() = lanGate.withLock {
        val device = repo.settings.value["pairDevice"]
        repo.settings(mapOf("pairDevice" to "", "pairHost" to "", "pairPort" to "", "pairExpiry" to ""))
        if (!device.isNullOrEmpty() && isUuid(device)) secrets.clear("token-$device")
    }

    suspend fun submit(requests: List<SubmitRequest>) = lanGate.withLock {
        val session = pairSession() ?: throw WorkshopException("请先在设置里连接电脑。")
        var finished = 0
        for (request in requests) {
            val fresh = SubmissionEnvelope.create(request)
            val pending = repo.submissions(session.deviceId).firstOrNull {
                it.batchId == null && it.fingerprint == fresh.fingerprint
            }
            val envelope = if (pending != null) SubmissionEnvelope(pending.id, fresh.body) else fresh.also {
                secrets.put("submit-" + it.key, it.body)
                repo.beginSubmission(it.key, session.deviceId, it.fingerprint)
            }
            try {
                repo.finishSubmission(envelope.key, lan.submit(session, envelope))
                secrets.clear("submit-" + envelope.key)
                finished++
            } catch (e: WorkshopException) {
                if (finished == 0) throw e
                throw WorkshopException("有 $finished 批已交给电脑。剩下的请从队列重试。", e.code)
            }
        }
    }

    suspend fun retrySubmission(id: String) = lanGate.withLock {
        val session = pairSession() ?: throw WorkshopException("请先连接电脑。")
        val entry = repo.submissions(session.deviceId).firstOrNull { it.id == id && it.batchId == null }
            ?: return@withLock
        val body = secrets.get("submit-$id") ?: throw WorkshopException("这条待提交内容已失效，请重新解析。")
        val envelope = SubmissionEnvelope(id, body)
        if (envelope.fingerprint != entry.fingerprint) throw WorkshopException("这批内容已变化，请重新提交。")
        repo.finishSubmission(id, lan.submit(session, envelope))
        secrets.clear("submit-$id")
    }

    fun enqueueLocal(media: List<Pair<PreviewMedia, TrackChoice>>, preset: String, advanced: JSONObject) {
        repo.enqueue(media.map { (item, choice) ->
            val opts = JSONObject().put("presetId", preset).put("advanced", advanced)
            val source = item.source
            if (source == null) {
                opts.put("input", checkNotNull(item.localPath))
                EnqueueItem(item.title, "local", opts)
            } else {
                opts.put("mediaId", item.mediaId).put("audioOnly", choice.video == null)
                    .put("videoId", choice.video ?: JSONObject.NULL)
                    .put("audioId", choice.audio ?: JSONObject.NULL)
                EnqueueItem(item.title, "url", opts, source.selectedUrl)
            }
        })
    }

    fun enqueueTransfer(device: String, asset: RemoteAsset) {
        val owner = "$device:" + asset.id
        if (repo.asset(owner)?.pending == false) throw WorkshopException("这件成品已经保存到手机。")
        val current = repo.jobs.value.firstOrNull { it.kind == "transfer" && it.options.optString("owner") == owner }
        if (current != null && current.state != "completed") {
            val action = when (current.state) {
                "paused" -> "resume"
                "failed", "cancelled" -> "retry"
                else -> null
            }
            if (action != null) repo.action(current.id, action)
            return
        }
        repo.enqueue(listOf(EnqueueItem(asset.name, "transfer", JSONObject().put("owner", owner)
            .put("deviceId", device).put("asset", asset.json()))))
    }
}
