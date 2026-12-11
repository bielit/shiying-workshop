package cn.shiying.workshop.torrent

import android.content.Context
import android.net.ConnectivityManager
import android.net.LinkProperties
import android.net.Network
import android.net.NetworkCapabilities
import android.net.Uri
import android.os.Build
import android.util.Log
import cn.shiying.workshop.DownloadDestination
import cn.shiying.workshop.WorkshopException
import cn.shiying.workshop.engine.ProxySettings
import cn.shiying.workshop.newId
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.runInterruptible
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import java.io.File

class TorrentCoordinator internal constructor(
    private val context: Context,
    private val repository: TorrentRepository,
    private val manualProxy: () -> ProxySettings?,
    private val staticProxy: () -> TorrentSystemProxy,
) {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val gate = Mutex()
    private val diagnoses = Mutex()
    private val disk = TorrentDisk(context)
    private val publisher = TorrentPublisher(context, repository, disk)
    private val connectivity = context.getSystemService(ConnectivityManager::class.java)
    private val mutableStats = MutableStateFlow<Map<String, TorrentLiveStats>>(emptyMap())
    private val mutablePrefs = MutableStateFlow(TorrentPreferences())
    private val mutableActive = MutableStateFlow(0)
    private val mutableNotice = MutableStateFlow<String?>(null)
    val tasks = repository.tasks
    val collections = repository.collections
    val liveStats = mutableStats.asStateFlow()
    val preferences = mutablePrefs.asStateFlow()
    val serviceTaskCount = mutableActive.asStateFlow()
    val notice = mutableNotice.asStateFlow()

    private var initialized = false
    private var engine: TorrentEngine? = null
    private var engineNetwork: CurrentNetwork? = null
    private var service: TorrentService? = null
    private var startRequested = false
    private var startDeferred = false
    private var timedOut = false
    private var ticker: Job? = null
    private var publishing: Pair<String, Job>? = null
    private val pendingDeletes = mutableSetOf<String>()

    private val networkCallback = object : ConnectivityManager.NetworkCallback() {
        override fun onAvailable(network: Network) = networkChanged()
        override fun onLost(network: Network) = networkChanged()
        override fun onCapabilitiesChanged(network: Network, capabilities: NetworkCapabilities) = networkChanged()
        override fun onLinkPropertiesChanged(network: Network, linkProperties: LinkProperties) = networkChanged()
    }

    suspend fun initialize() = withContext(Dispatchers.IO) {
        gate.withLock {
            if (initialized) return@withLock
            repository.recover()
            mutablePrefs.value = repository.preferences()
            initialized = true
            connectivity.registerDefaultNetworkCallback(networkCallback)
            refreshSchedule()
        }
    }

    private fun networkChanged() {
        scope.launch {
            gate.withLock {
                if (initialized) refreshSchedule()
            }
        }
    }

    internal fun onForeground() {
        scope.launch {
            gate.withLock {
                startDeferred = false
                timedOut = false
                if (initialized) refreshSchedule()
            }
        }
    }

    suspend fun addMagnet(uri: String): String = command {
        val parsed = parseUserInput { parseMagnet(uri) }
        val task = TorrentTask(newId(), "magnet", parsed.title, TorrentSource(parsed.uri, trackers = parsed.trackers),
            taskPolicy(), parsed.infohashV1, parsed.infohashV2)
        repository.insert(task)
    }

    @Suppress("UNUSED_PARAMETER")
    suspend fun addTorrentBytes(bytes: ByteArray, displayName: String): String = command {
        val parsed = parseUserInput { parseTorrentBytes(bytes) }
        var task = TorrentTask(newId(), "file", parsed.title, TorrentSource(trackers = parsed.trackers), taskPolicy())
        task = task.withManifest(parsed)
        val file = File(disk.taskDir(task.id), SOURCE_FILE)
        disk.write(file, parsed.safeTorrentBytes)
        try {
            val id = repository.insert(task, parsed.files)
            if (id != task.id) disk.cleanTask(task.id)
            id
        } catch (error: Exception) {
            if (repository.find(task.id) == null) runCatching { disk.cleanTask(task.id) }
            throw error
        }
    }

    suspend fun confirmSelection(taskId: String, selectedIndices: Collection<Int>, destination: DownloadDestination?,
        sequential: Boolean) = command {
        val task = requireTask(taskId)
        require(task.contentState == "awaiting_selection" && task.policy.manifest) { "任务尚未生成可选文件清单。" }
        checkDestination(destination)
        ensureUnique(task)
        repository.select(task.copy(contentState = "queued", userIntent = "run", destination = destination,
            sequential = sequential, updatedAt = now()), selectedIndices.toSet())
    }

    suspend fun pause(taskId: String) = command {
        val task = requireTask(taskId)
        pauseTask(task)
    }

    suspend fun resume(taskId: String) = command {
        val task = requireTask(taskId)
        val state = requireNotNull(task.contentStateAfterResume()) { "该任务当前无法继续。" }
        ensureUnique(task)
        timedOut = false
        repository.save(task.copy(contentState = state,
            userIntent = "run", errorCode = null, errorMessage = null, updatedAt = now()))
    }

    suspend fun retryMetadata(taskId: String) = command {
        val task = requireTask(taskId)
        require(task.contentState in setOf("metadata", "queued", "failed") &&
            !task.policy.manifest && task.source.magnet != null &&
            task.userIntent != "cancel") { "该任务当前无法重新读取清单。" }
        ensureUnique(task)
        dropHandle(taskId, save = false)
        timedOut = false
        repository.save(task.copy(contentState = "metadata", userIntent = "run", errorCode = null,
            errorMessage = null, updatedAt = now()))
    }

    suspend fun retryPublish(taskId: String, destination: DownloadDestination? = null) = command {
        val task = requireTask(taskId)
        require(task.contentState == "failed" && task.policy.verified && task.userIntent != "cancel" &&
            task.errorCode == "publish") { "该任务当前无法重新发布。" }
        checkDestination(destination)
        ensureUnique(task)
        repository.save(task.copy(contentState = "queued", userIntent = "run", destination = destination ?: task.destination,
            errorCode = null, errorMessage = null, updatedAt = now()))
    }

    suspend fun stopSeed(taskId: String) = command {
        val task = requireTask(taskId)
        require(task.contentState == "published" && task.shareState == "seeding") { "该任务当前未安排做种。" }
        finishSharing(task, "stopped_manual")
    }

    suspend fun cancel(taskId: String) = command {
        val task = requireTask(taskId)
        if (task.contentState == "published") {
            if (task.shareState == "seeding") finishSharing(task, "stopped_manual")
        } else {
            repository.save(task.copy(contentState = "cancelled", userIntent = "cancel", updatedAt = now()))
            dropHandle(taskId, save = false)
            if (publishing?.first == taskId) publishing?.second?.cancel()
            else cleanCancelled(taskId)
        }
    }

    suspend fun delete(taskId: String) = command {
        val task = requireTask(taskId)
        if (publishing?.first == taskId) {
            pendingDeletes += taskId
            repository.save(task.copy(contentState = "cancelled", userIntent = "cancel", updatedAt = now()))
            publishing?.second?.cancel()
        } else {
            dropHandle(taskId, save = false)
            publisher.reconcile(taskId)
            repository.delete(taskId)
            runCatching { disk.cleanTask(taskId) }
        }
    }

    suspend fun updatePreferences(prefs: TorrentPreferences) = command {
        repository.updatePreferences(prefs)
        mutablePrefs.value = repository.preferences()
    }

    suspend fun refreshTrackers(): List<String> {
        initialize()
        val route = resolvePolicy(preferences.value, currentNetwork().vpnActive)
        val trackers = runInterruptible(Dispatchers.IO) { refreshPublicTrackers(route) }
        command {
            val prior = repository.preferences()
            repository.updatePreferences(prior.copy(trackers = trackers, trackersUpdatedAt = now()))
            mutablePrefs.value = repository.preferences()
        }
        return trackers
    }

    suspend fun diagnoseNetwork(): TorrentDiagnosisReport {
        initialize()
        return diagnoses.withLock {
            val prefs = preferences.value
            runInterruptible(Dispatchers.IO) {
                val network = currentNetwork()
                diagnoseTorrentNetwork(prefs, network.type, runCatching { resolvePolicy(prefs, network.vpnActive) },
                    vpnActive = network.vpnActive)
            }
        }
    }

    suspend fun listFiles(taskId: String): List<TorrentFileEntry> = withContext(Dispatchers.IO) {
        initialize()
        repository.listFiles(taskId)
    }

    suspend fun collectionFiles(collectionId: String): List<TorrentAssetFile> = withContext(Dispatchers.IO) {
        initialize()
        repository.collectionFiles(collectionId)
    }

    internal suspend fun serviceReady(instance: TorrentService) {
        initialize()
        gate.withLock {
            service = instance
            startRequested = false
            startDeferred = false
            refreshSchedule()
            if (mutableActive.value == 0) instance.finishIdle()
        }
    }

    internal fun serviceEnded(instance: TorrentService, timeout: Boolean) {
        scope.launch {
            gate.withLock {
                if (service != null && service !== instance) return@withLock
                val wasReady = service === instance
                service = null
                startRequested = false
                if (timeout) {
                    timedOut = true
                    startDeferred = true
                }
                publishing?.second?.cancel()
                val running = tasks.value.filter { it.userIntent == "run" && it.isTorrentWorkEligible() }
                if (timeout) {
                    mutableNotice.value = "系统后台运行时限已到。打开应用后可以手动继续。"
                    for (task in running) {
                        repository.save(task.copy(userIntent = "pause",
                            contentState = task.contentStateAfterPause(),
                            updatedAt = now()))
                    }
                } else for (task in running.filter { it.contentState == "downloading" }) {
                    repository.save(task.copy(contentState = "queued", updatedAt = now()))
                }
                shutdownEngine()
                ticker?.cancel()
                ticker = null
                mutableActive.value = 0
                if (!timeout && wasReady) refreshSchedule()
            }
        }
    }

    internal suspend fun pauseAll() = command {
        for (task in tasks.value.filter { it.userIntent == "run" && it.isTorrentWorkEligible() }) pauseTask(task)
    }

    private fun pauseTask(input: TorrentTask) {
        if (input.userIntent != "run" || !input.isTorrentWorkEligible()) return
        val task = dropHandle(input.id) ?: input
        repository.save(task.copy(userIntent = "pause",
            contentState = task.contentStateAfterPause(),
            updatedAt = now()))
        if (publishing?.first == task.id) publishing?.second?.cancel()
    }

    private suspend fun <T> command(action: () -> T): T = withContext(Dispatchers.IO) {
        initialize()
        gate.withLock {
            val result = action()
            startDeferred = false
            refreshSchedule()
            result
        }
    }

    private fun refreshSchedule() {
        val prefs = preferences.value
        val activeNetwork = currentNetwork()
        val (network, iface, vpnActive) = activeNetwork
        val wifiBlocked = wifiPaused(prefs, network)
        val linkBlocked = wifiBlocked || network == TorrentNetwork.OFFLINE
        val candidates = tasks.value.asReversed().filter { it.userIntent == "run" && it.isTorrentWorkEligible() }
        val guarded = candidates.filter { wifiBlocked }.associate { task ->
            task.id to TorrentLiveStats(wantedDone = task.downloadedBytes, wantedTotal = task.selectedBytes, wifiPaused = true)
        }
        if (linkBlocked || timedOut || candidates.isEmpty()) {
            publishing?.second?.cancel()
            shutdownEngine()
            if (wifiBlocked) mutableStats.value = guarded
            else mutableStats.value = emptyMap()
            for (task in candidates.filter { it.contentState == "downloading" }) {
                val current = repository.find(task.id) ?: continue
                repository.save(current.copy(contentState = "queued", updatedAt = now()))
            }
            setServiceCount(if (publishing == null) 0 else 1)
            return
        }
        val route = runCatching { resolvePolicy(prefs, vpnActive) }
        val policy = route.getOrNull()
        val publishable = candidates.filter { it.policy.verified && it.contentState in setOf("queued", "publishing") }
        val networkTasks = candidates.filter { phase(it) != null }
        if (policy == null && networkTasks.isNotEmpty()) {
            mutableNotice.value = "磁力代理无法使用。请关闭磁力代理，或检查手动静态代理设置。"
            shutdownEngine()
        } else if (mutableNotice.value != null && !startDeferred && policy != null) mutableNotice.value = null
        val count = publishable.size + if (policy == null) 0 else networkTasks.size
        setServiceCount(count.coerceAtLeast(if (publishing == null) 0 else 1))
        if (count == 0) return
        if (service == null) {
            if (!startRequested && !startDeferred) {
                startRequested = true
                try {
                    TorrentService.launch(context)
                } catch (e: IllegalStateException) {
                    Log.w("ShiyingTorrent", "launch service deferred", e)
                    startRequested = false
                    startDeferred = true
                    mutableNotice.value = "系统暂时不允许后台启动。打开应用后会继续等待中的磁力任务。"
                } catch (e: SecurityException) {
                    Log.w("ShiyingTorrent", "launch service blocked", e)
                    startRequested = false
                    startDeferred = true
                    mutableNotice.value = "暂时无法启动磁力后台服务。"
                }
            }
            return
        }

        if (publishing == null) publishable.firstOrNull()?.let(::startPublishing)
        if (policy != null) {
            val targetInterface = if (prefs.wifiOnly) iface else null
            if (engine != null && (engineNetwork != activeNetwork || engine?.network != policy ||
                engine?.interfaceName != targetInterface)) shutdownEngine()
            val wanted = buildMap<String, Pair<TorrentTask, TorrentWork>> {
                for (work in TorrentWork.entries) networkTasks.filter { phase(it) == work }.take(2)
                    .forEach { put(it.id, it to work) }
            }
            val active = engine?.ids().orEmpty()
            for (id in active - wanted.keys) {
                val task = dropHandle(id) ?: continue
                if (task.contentState == "downloading") repository.save(task.copy(contentState = "queued", updatedAt = now()))
            }
            if (wanted.isNotEmpty() && engine == null) {
                try {
                    require("arm64-v8a" in Build.SUPPORTED_ABIS)
                    engine = TorrentEngine(disk, policy, prefs, targetInterface)
                    engineNetwork = activeNetwork
                } catch (e: LinkageError) {
                    Log.e("ShiyingTorrent", "native torrent engine load failed", e)
                    for ((task, work) in wanted.values) engineFailure(task, work, "这部手机暂时无法使用磁力下载。")
                } catch (e: Exception) {
                    Log.e("ShiyingTorrent", "torrent engine init failed", e)
                    for ((task, work) in wanted.values) engineFailure(task, work, "暂时无法启动磁力下载。")
                }
            }
            for ((id, pair) in wanted) {
                val (initial, work) = pair
                val running = engine ?: break
                if (id in running.ids()) continue
                val task = repository.find(initial.id) ?: continue
                try {
                    running.start(task, work, if (work == TorrentWork.METADATA) emptyList() else repository.listFiles(id))
                    if (work == TorrentWork.DOWNLOAD) repository.save(task.copy(contentState = "downloading", updatedAt = now()))
                } catch (e: Exception) {
                    Log.e("ShiyingTorrent", "torrent task start failed: $id ($work)", e)
                    engineFailure(task, work, "无法读取任务数据或启动连接。")
                }
            }
            if (engine?.ids().isNullOrEmpty()) shutdownEngine()
        }
        if (ticker == null && (engine != null || publishing != null || networkTasks.isNotEmpty() && policy != null)) {
            ticker = scope.launch {
                while (isActive) {
                    delay(1000)
                    gate.withLock {
                        if (service == null) return@withLock
                        sampleEngine()
                        refreshSchedule()
                    }
                }
            }
        }
    }

    private fun sampleEngine() {
        val running = engine ?: return
        val stats = mutableMapOf<String, TorrentLiveStats>()
        val progress = mutableListOf<TorrentTask>()
        for (id in running.ids()) {
            val task = repository.find(id) ?: continue
            val work = phase(task) ?: continue
            try {
                val sample = running.sample(id) ?: continue
                stats[id] = sample.stats
                if (sample.error) {
                    engineFailure(task, work, "下载引擎遇到文件或连接错误。")
                    continue
                }
                when (work) {
                    TorrentWork.METADATA -> {
                        val parsed = running.metadata(id)
                        if (parsed != null) {
                            running.remove(id, save = false)
                            disk.write(File(disk.taskDir(id), SOURCE_FILE), parsed.safeTorrentBytes)
                            if (!repository.storeManifest(task.withManifest(parsed), parsed.files)) {
                                fail(task, "metadata", "已有相同磁力任务。")
                            }
                        } else if (running.metadataExpired(id)) {
                            engineFailure(task, work, "暂时没有找到可以提供文件清单的分享者。")
                        }
                    }
                    TorrentWork.DOWNLOAD -> {
                        val current = task.withProgress(sample)
                        if (sample.complete) {
                            reportCheckpoint(id, running.remove(id))
                            repository.save(current.copy(contentState = "queued", downloadedBytes = task.selectedBytes,
                                policy = task.policy.copy(verified = true), updatedAt = now()))
                        } else progress += current
                    }
                    TorrentWork.SEED -> {
                        val current = task.withProgress(sample)
                        val stopped = shareStopState(task.policy, task.selectedBytes, current.uploadedBytes, current.seedingSeconds)
                        if (stopped != null) finishSharing(current, stopped) else progress += current
                    }
                }
            } catch (e: Exception) {
                Log.e("ShiyingTorrent", "torrent sample/metadata failed: $id ($work)", e)
                engineFailure(task, work, "无法校验磁力任务数据。")
            }
        }
        repository.saveProgress(progress)
        mutableStats.value = stats.filterKeys { it in running.ids() }
        if (running.ids().isEmpty()) shutdownEngine()
    }

    private fun startPublishing(task: TorrentTask) {
        repository.save(task.copy(contentState = "publishing", updatedAt = now()))
        publishing = task.id to scope.launch {
            try {
                publisher.publish(task, repository.listFiles(task.id)) { collection, assets ->
                    gate.withLock {
                        val current = checkNotNull(repository.find(task.id))
                        check(current.contentState == "publishing" && current.userIntent == "run")
                        val initialStop = shareStopState(current.policy, current.selectedBytes, current.uploadedBytes,
                            current.seedingSeconds)
                        repository.finishPublication(current.copy(contentState = "published",
                            shareState = if (current.policy.seedMode == "stop") "none" else initialStop ?: "seeding",
                            updatedAt = now()), collection, assets)
                    }
                }
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (e: Exception) {
                Log.e("ShiyingTorrent", "torrent publish failed: ${task.id}", e)
                gate.withLock {
                    repository.find(task.id)?.takeIf { it.contentState == "publishing" }?.let {
                        fail(it, "publish", "成品发布失败。请检查保存位置的授权和剩余空间后重试。")
                    }
                }
            } finally {
                withContext(NonCancellable) {
                    gate.withLock {
                        publishing = null
                        val current = repository.find(task.id)
                        when {
                            task.id in pendingDeletes -> {
                                pendingDeletes.remove(task.id)
                                if (runCatching { publisher.reconcile(task.id) }.isSuccess) {
                                    repository.delete(task.id)
                                    runCatching { disk.cleanTask(task.id) }
                                } else mutableNotice.value = "保存位置暂时不可访问，请恢复授权后重新移除任务。"
                            }
                            current?.contentState == "cancelled" -> cleanCancelled(task.id)
                            current?.contentState == "published" && current.shareState != "seeding" ->
                                runCatching { disk.cleanPayload(task.id) }
                            current?.contentState == "publishing" ->
                                repository.save(current.copy(contentState = "queued", updatedAt = now()))
                        }
                        refreshSchedule()
                    }
                }
            }
        }
    }

    private fun setServiceCount(count: Int) {
        mutableActive.value = count
        if (count == 0) {
            ticker?.cancel()
            ticker = null
            if (service != null) {
                val ended = service
                service = null
                ended?.finishIdle()
            }
        }
    }

    private fun dropHandle(id: String, save: Boolean = true): TorrentTask? {
        val task = repository.find(id)
        val running = engine ?: return task
        if (id !in running.ids()) return task
        val sample = if (save) runCatching { running.sample(id, checkpoint = false) }.getOrNull() else null
        reportCheckpoint(id, running.remove(id, save))
        mutableStats.value = mutableStats.value - id
        return if (task != null && sample != null) task.withProgress(sample) else task
    }

    private fun shutdownEngine() {
        val running = engine ?: return
        engine = null
        engineNetwork = null
        val finalProgress = running.ids().mapNotNull { id ->
            val task = repository.find(id) ?: return@mapNotNull null
            val sample = runCatching { running.sample(id, checkpoint = false) }.getOrNull()
            if (sample != null) task.withProgress(sample) else task
        }
        try {
            running.stop().forEach { (id, saved) -> reportCheckpoint(id, saved) }
        } finally {
            mutableStats.value = emptyMap()
            repository.saveProgress(finalProgress, force = true)
        }
    }

    private fun reportCheckpoint(id: String, saved: Boolean) {
        if (!saved) Log.w("ShiyingTorrent", "torrent resume checkpoint failed or timed out: $id")
    }

    private fun finishSharing(task: TorrentTask, state: String) {
        val current = dropHandle(task.id, save = false) ?: task
        repository.save(task.copy(shareState = state, userIntent = "stop_seed",
            downloadedBytes = maxOf(task.downloadedBytes, current.downloadedBytes),
            uploadedBytes = maxOf(task.uploadedBytes, current.uploadedBytes),
            seedingSeconds = maxOf(task.seedingSeconds, current.seedingSeconds), updatedAt = now()))
        runCatching { disk.cleanPayload(task.id) }
    }

    private fun engineFailure(task: TorrentTask, work: TorrentWork, text: String) {
        val current = runCatching { dropHandle(task.id, save = work != TorrentWork.METADATA) }.getOrNull() ?: task
        if (work == TorrentWork.SEED) {
            // Published assets still exist. Pause the share so the user can retry it.
            repository.save(current.copy(userIntent = "pause", errorCode = "seed", errorMessage = text, updatedAt = now()))
        } else fail(current, if (work == TorrentWork.METADATA) "metadata" else "download", text)
    }

    private fun fail(task: TorrentTask, code: String, text: String) {
        repository.save(task.copy(contentState = "failed", errorCode = code, errorMessage = text, updatedAt = now()))
    }

    private fun cleanCancelled(id: String) {
        if (runCatching { publisher.reconcile(id) }.isSuccess) runCatching { disk.cleanTask(id) }
    }

    private fun phase(task: TorrentTask): TorrentWork? = when {
        task.contentState == "metadata" -> TorrentWork.METADATA
        !task.policy.verified && task.contentState in setOf("queued", "downloading") -> TorrentWork.DOWNLOAD
        task.contentState == "published" && task.shareState == "seeding" -> TorrentWork.SEED
        else -> null
    }

    private fun requireTask(id: String): TorrentTask = repository.find(id) ?: throw WorkshopException("磁力任务已不存在。")

    private fun ensureUnique(task: TorrentTask) {
        require(tasks.value.none { other -> other.id != task.id && other.contentState !in setOf("cancelled", "failed") &&
            (other.contentState != "published" || other.shareState == "seeding") &&
            (task.infohashV1 != null && task.infohashV1 == other.infohashV1 ||
                task.infohashV2 != null && task.infohashV2 == other.infohashV2) }) { "已有相同磁力任务。" }
    }

    private fun checkDestination(destination: DownloadDestination?) {
        if (destination?.path?.startsWith("content://") != true) return
        val uri = Uri.parse(destination.path)
        require(android.provider.DocumentsContract.isTreeUri(uri) && context.contentResolver.persistedUriPermissions.any {
            it.uri == uri && it.isReadPermission && it.isWritePermission
        }) { "请选择已授权的文件夹。" }
    }

    private data class CurrentNetwork(
        val type: TorrentNetwork = TorrentNetwork.OFFLINE,
        val interfaceName: String? = null,
        val vpnActive: Boolean = false,
        val handle: Network? = null,
    )

    private fun currentNetwork(): CurrentNetwork {
        val network = connectivity.activeNetwork ?: return CurrentNetwork()
        val caps = connectivity.getNetworkCapabilities(network) ?: return CurrentNetwork()
        val vpnActive = caps.hasTransport(NetworkCapabilities.TRANSPORT_VPN)
        val type = when {
            caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) -> TorrentNetwork.WIFI
            caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) -> TorrentNetwork.MOBILE
            else -> TorrentNetwork.OTHER
        }
        return CurrentNetwork(type, connectivity.getLinkProperties(network)?.interfaceName, vpnActive, network)
    }

    private fun resolvePolicy(prefs: TorrentPreferences, vpnActive: Boolean) =
        if (!prefs.useProxy) resolveNetworkPolicy(prefs, allowFakeIp = vpnActive)
        else {
            val manual = manualProxy()
            resolveNetworkPolicy(prefs, manual, if (manual == null) staticProxy() else TorrentSystemProxy(),
                allowFakeIp = vpnActive)
        }

    private fun taskPolicy() = preferences.value.let { TorrentTaskPolicy(it.seedMode, it.shareRatio, it.seedMinutes) }

    private fun TorrentTask.withManifest(parsed: ParsedTorrent) = copy(
        title = parsed.title, infohashV1 = parsed.infohashV1, infohashV2 = parsed.infohashV2,
        source = source.copy(fileName = SOURCE_FILE,
            trackers = if (sourceKind == "file") parsed.trackers else source.trackers),
        contentState = "awaiting_selection", policy = policy.copy(manifest = true),
        isPrivate = parsed.isPrivate, isMultiFile = parsed.isMultiFile, pieceLength = parsed.pieceLength,
        totalBytes = parsed.files.filterNot { it.isPad }.sumOf { it.sizeBytes }, updatedAt = now(),
    )

    private fun TorrentTask.withProgress(sample: TorrentEngineSample) = checkNotNull(mergeProgress(copy(
        downloadedBytes = if (policy.verified) selectedBytes else sample.stats.wantedDone,
        uploadedBytes = sample.uploaded, seedingSeconds = sample.seedingSeconds, updatedAt = now(),
    ), force = true))

    private fun <T> parseUserInput(parse: () -> T): T = try {
        parse()
    } catch (invalid: IllegalArgumentException) {
        throw WorkshopException(invalid.message ?: "磁力链接或种子文件无效。")
    } catch (_: java.nio.charset.CharacterCodingException) {
        throw WorkshopException("磁力链接或种子文件的文字编码无效。")
    }

    private fun now() = System.currentTimeMillis()

    private companion object {
        const val SOURCE_FILE = "source.torrent"
    }
}
