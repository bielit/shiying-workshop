package cn.shiying.workshop.torrent

import android.os.SystemClock
import org.libtorrent4j.AddTorrentParams
import org.libtorrent4j.AlertListener
import org.libtorrent4j.Priority
import org.libtorrent4j.SessionManager
import org.libtorrent4j.SessionParams
import org.libtorrent4j.SettingsPack
import org.libtorrent4j.Sha256Hash
import org.libtorrent4j.StorageMode
import org.libtorrent4j.TorrentFlags
import org.libtorrent4j.TorrentHandle
import org.libtorrent4j.TorrentInfo
import org.libtorrent4j.Vectors
import org.libtorrent4j.alerts.Alert
import org.libtorrent4j.alerts.AlertType
import org.libtorrent4j.alerts.MetadataReceivedAlert
import org.libtorrent4j.alerts.SaveResumeDataAlert
import org.libtorrent4j.alerts.SaveResumeDataFailedAlert
import org.libtorrent4j.alerts.TorrentAlert
import org.libtorrent4j.swig.address
import org.libtorrent4j.swig.add_torrent_params
import org.libtorrent4j.swig.error_code
import org.libtorrent4j.swig.int_string_map
import org.libtorrent4j.swig.ip_filter
import org.libtorrent4j.swig.libtorrent
import org.libtorrent4j.swig.load_torrent_limits
import org.libtorrent4j.swig.peer_info
import org.libtorrent4j.swig.torrent_flags_t
import org.libtorrent4j.swig.settings_pack.bool_types as Bool
import org.libtorrent4j.swig.settings_pack.int_types as IntKey
import org.libtorrent4j.swig.settings_pack.proxy_type_t as ProxyType
import org.libtorrent4j.swig.settings_pack.string_types as TextKey
import java.io.File
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicReference

// libtorrent 2.1's override flags are not exposed by libtorrent4j 2.1.0-39.
private const val OVERRIDE_TRACKERS = 1 shl 11
private const val OVERRIDE_WEB_SEEDS = 1 shl 12

internal enum class TorrentWork { METADATA, DOWNLOAD, SEED }

internal data class TorrentEngineSample(
    val stats: TorrentLiveStats,
    val uploaded: Long,
    val seedingSeconds: Double,
    val complete: Boolean,
    val error: Boolean,
)

internal class TorrentEngine(
    private val disk: TorrentDisk,
    val network: TorrentNetworkPolicy,
    private val prefs: TorrentPreferences,
    val interfaceName: String?,
) {
    private class Running(val handle: TorrentHandle, val phase: TorrentWork, val task: TorrentTask,
        val originalTrackers: List<String>) {
        val checkpoint = AtomicReference<TorrentCheckpoint?>()
        val started = SystemClock.elapsedRealtime()
        var previousSample = started
        var previousUpload = 0L
        var uploaded = task.uploadedBytes
        var seedingSeconds = task.seedingSeconds
        var lastCheckpoint = started
    }

    private val tasks = ConcurrentHashMap<String, Running>()
    private val manager = SessionManager()
    private val listener = object : AlertListener {
        override fun types() = intArrayOf(AlertType.METADATA_RECEIVED.swig(), AlertType.SAVE_RESUME_DATA.swig(),
            AlertType.SAVE_RESUME_DATA_FAILED.swig())

        override fun alert(alert: Alert<*>) {
            val handle = (alert as? TorrentAlert<*>)?.handle() ?: return
            val job = tasks.values.firstOrNull { it.handle.swig().eq(handle.swig()) }
            when (alert) {
                is MetadataReceivedAlert -> {
                    handle.pause()
                    if (handle.torrentFile()?.isPrivate == true) {
                        handle.setFlags(TorrentFlags.DISABLE_DHT.or_(TorrentFlags.DISABLE_PEX))
                        if (job != null) handle.replaceTrackers(job.originalTrackers.map(::tracker))
                    }
                }
                is SaveResumeDataAlert -> if (job != null) finishCheckpoint(job) {
                    saveTorrentCheckpoint(resumeFile(job.task.id), AddTorrentParams.writeResumeDataBuf(alert.params()))
                }
                is SaveResumeDataFailedAlert -> if (job != null) finishCheckpoint(job) { false }
            }
        }
    }

    init {
        try {
            manager.addListener(listener)
            manager.start(SessionParams(settings()))
            check(manager.isRunning)
            manager.swig().set_ip_filter(publicAddressFilter(network.allowFakeIp))
        } catch (error: Throwable) {
            runCatching { manager.stop() }
            throw error
        }
    }

    fun ids(): Set<String> = tasks.keys.toSet()

    fun start(task: TorrentTask, phase: TorrentWork, files: List<TorrentFileEntry> = emptyList()) {
        val payload = disk.payload(task.id)
        check(payload.isDirectory || payload.mkdirs())
        val originals = filterTrackers(task.source.trackers, udp = !network.usingProxy)
        val trackers = network.trackersForTask(originals, task.isPrivate)
        val metadata = phase == TorrentWork.METADATA
        val saved: AddTorrentParams?
        val params: AddTorrentParams
        val priorities: Array<Priority>
        if (metadata) {
            saved = null
            val raw = checkNotNull(task.source.magnet)
            // Only the identifiers enter the native magnet parser, whose other options are intentionally unused.
            params = AddTorrentParams.parseMagnetUri(raw.substringBefore("&tr="))
            priorities = emptyArray()
        } else {
            val source = readSource(task)
            val info = source.torrentInfo
            check(matches(info, task) && info.isPrivate == task.isPrivate)
            val native = nativeFiles(info)
            val selectedByPath = files.associateBy { it.relPath }
            require(native.filterNot { it.isPad }.all { entry ->
                selectedByPath[entry.relPath]?.let { !it.isPad && it.sizeBytes == entry.sizeBytes } == true
            } && native.count { !it.isPad } == files.count { !it.isPad }) {
                "下载引擎的文件清单与已校验清单不一致。"
            }
            priorities = Array(native.size) { index ->
                val entry = native[index]
                if (!entry.isPad && selectedByPath[entry.relPath]?.selected == true) Priority.DEFAULT else Priority.IGNORE
            }
            saved = readResume(task)
            if (saved != null) {
                saved.torrentInfo = source.torrentInfo
                if (saved.swig().get_merkle_trees().isEmpty()) {
                    saved.swig().set_merkle_trees(source.swig().get_merkle_trees())
                    saved.swig().set_merkle_tree_mask(source.swig().get_merkle_tree_mask())
                }
                params = saved
            } else params = source
        }
        params.savePath = payload.absolutePath
        params.storageMode = StorageMode.STORAGE_MODE_SPARSE
        params.setTrackers(trackers)
        params.trackerTiers = List(trackers.size) { 0 }
        params.urlSeeds = emptyList()
        params.swig().set_renamed_files(int_string_map())
        params.setDhtNodes(emptyList())
        if (saved == null) params.peers(emptyList())
        params.bannedPeers(emptyList())
        params.piecePriorities(emptyArray())
        if (!metadata) params.filePriorities(priorities)
        var flags = TorrentFlags.PAUSED.or_(TorrentFlags.UPDATE_SUBSCRIBE).or_(TorrentFlags.APPLY_IP_FILTER)
            .or_(TorrentFlags.DUPLICATE_IS_ERROR).or_(TorrentFlags.DISABLE_LSD)
            .or_(torrent_flags_t.from_int(OVERRIDE_TRACKERS or OVERRIDE_WEB_SEEDS))
        if (metadata) flags = flags.or_(TorrentFlags.DEFAULT_DONT_DOWNLOAD)
        if (!metadata && task.sequential) flags = flags.or_(TorrentFlags.SEQUENTIAL_DOWNLOAD)
        if (task.isPrivate || network.usingProxy) flags = flags.or_(TorrentFlags.DISABLE_DHT).or_(TorrentFlags.DISABLE_PEX)
        // Restored pieces must still belong to the validated manifest and current save path.
        params.flags = flags
        val error = error_code()
        val nativeHandle = manager.swig().add_torrent(params.swig(), error)
        check(error.value() == 0) { "无法将种子加入下载引擎。" }
        val handle = TorrentHandle(nativeHandle)
        check(handle.isValid)
        tasks[task.id] = Running(handle, phase, task, originals)
        try {
            if (!metadata) handle.prioritizeFiles(priorities)
            handle.resume()
            if (!metadata) handle.replaceTrackers(trackers.map(::tracker))
            handle.forceReannounce(0, -1, TorrentHandle.IGNORE_MIN_INTERVAL)
        } catch (errorStarting: Throwable) {
            remove(task.id, save = false)
            throw errorStarting
        }
    }

    fun metadata(id: String): ParsedTorrent? {
        val job = tasks[id] ?: return null
        val handle = job.handle
        val info = handle.torrentFile() ?: return null
        if (!info.isValid) return null
        handle.pause()
        if (info.isPrivate) {
            handle.setFlags(TorrentFlags.DISABLE_DHT.or_(TorrentFlags.DISABLE_PEX))
            handle.replaceTrackers(job.originalTrackers.map(::tracker))
        }
        val bytes = info.swig().get_info_section()
        val size = bytes.size()
        require(size in 1L..(MAX_TORRENT_BYTES - 8).toLong()) { "下载到的种子清单超过大小限制。" }
        val parsed = parseTorrentBytes("d4:info".toByteArray() +
            ByteArray(size.toInt()) { bytes.at(it.toLong()) } + byteArrayOf('e'.code.toByte()))
        require(matches(info, job.task) && (job.task.infohashV1 == null || job.task.infohashV1 == parsed.infohashV1) &&
            (job.task.infohashV2 == null || job.task.infohashV2 == parsed.infohashV2)) { "收到的种子与磁力链接不符。" }
        return parsed
    }

    fun sample(id: String, checkpoint: Boolean = true): TorrentEngineSample? {
        val job = tasks[id] ?: return null
        val handle = job.handle
        val status = handle.status(true)
        val now = SystemClock.elapsedRealtime()
        val delta = (status.totalPayloadUpload() - job.previousUpload).coerceAtLeast(0)
        job.uploaded += delta.coerceAtMost(Long.MAX_VALUE - job.uploaded)
        job.previousUpload = status.totalPayloadUpload()
        if (job.phase == TorrentWork.SEED && status.isFinished && !status.errorCode().isError) {
            job.seedingSeconds += (now - job.previousSample).coerceIn(0, 2_000) / 1000.0
        }
        job.previousSample = now
        val complete = status.isFinished && status.totalWantedDone() == status.totalWanted()
        if (checkpoint && job.phase != TorrentWork.METADATA && now - job.lastCheckpoint >= 30_000) {
            job.lastCheckpoint = now
            requestCheckpoint(job, pause = false)
        }
        val pending = peer_info.handshake.or_(peer_info.connecting).to_int()
        val stats = TorrentLiveStats(status.downloadRate(), status.uploadRate(), status.numPeers(), status.numSeeds(),
            status.listPeers(), handle.peerInfo().count { it.flags() and pending == 0 },
            handle.trackers().count { it.isVerified }, manager.dhtNodes(), status.totalWantedDone(),
            status.totalWanted(), usingProxy = network.usingProxy)
        return TorrentEngineSample(stats, job.uploaded, job.seedingSeconds, complete, status.errorCode().isError)
    }

    fun metadataExpired(id: String): Boolean = tasks[id]?.let { SystemClock.elapsedRealtime() - it.started >= 180_000 } == true

    fun freeze() {
        if (manager.isRunning) manager.pause()
    }

    fun remove(id: String, save: Boolean = true): Boolean {
        val job = tasks[id] ?: return true
        try {
            job.handle.pause()
            if (!save || job.phase == TorrentWork.METADATA) return true
            // A periodic request may precede pause. Only the subsequent flush counts as a saved pause.
            if (job.checkpoint.get()?.awaitCompletion(750) == false) return false
            return requestCheckpoint(job, pause = true)?.awaitSaved(1500) == true
        } finally {
            tasks.remove(id)
            manager.remove(job.handle)
        }
    }

    fun stop(checkpointMillis: Long = 1500L): Map<String, Boolean> =
        try {
            freeze()
            val deadline = SystemClock.elapsedRealtime() + checkpointMillis
            fun remaining() = (deadline - SystemClock.elapsedRealtime()).coerceAtLeast(0)
            val pending = tasks.values.filterNot { it.phase == TorrentWork.METADATA }.associateWith { it.checkpoint.get() }
            val flushes = mutableMapOf<Running, TorrentCheckpoint?>()
            for ((job, prior) in pending) if (prior == null) flushes[job] = requestCheckpoint(job, pause = true)
            for ((job, prior) in pending) {
                if (prior?.awaitCompletion(remaining()) == true && remaining() > 0) {
                    flushes[job] = requestCheckpoint(job, pause = true)
                }
            }
            pending.keys.associate { job -> job.task.id to (flushes[job]?.awaitSaved(remaining()) == true) }
        } finally {
            try {
                manager.stop()
            } finally {
                manager.removeListener(listener)
                tasks.clear()
            }
        }

    private fun requestCheckpoint(job: Running, pause: Boolean): TorrentCheckpoint? {
        if (!job.handle.isValid) return null
        val request = TorrentCheckpoint()
        if (!job.checkpoint.compareAndSet(null, request)) return null
        try {
            val flags = if (pause) TorrentHandle.FLUSH_DISK_CACHE else TorrentHandle.ONLY_IF_MODIFIED
            job.handle.saveResumeData(flags)
        } catch (_: RuntimeException) {
            job.checkpoint.compareAndSet(request, null)
            request.complete(false)
        }
        return request
    }

    private fun finishCheckpoint(job: Running, persist: () -> Boolean) {
        val request = job.checkpoint.get() ?: return
        val saved = runCatching(persist).getOrDefault(false)
        job.checkpoint.compareAndSet(request, null)
        request.complete(saved)
    }

    private fun resumeFile(id: String) = File(disk.taskDir(id), "resume.bin")
    private fun tracker(url: String) = org.libtorrent4j.AnnounceEntry(url)

    private fun nativeFiles(info: TorrentInfo): List<TorrentFileEntry> {
        val storage = info.files()
        require(storage.numFiles() in 1..10_000)
        val entries = List(storage.numFiles()) { index ->
            require(!storage.fileAbsolutePath(index) &&
                !storage.fileFlags(index).and_(org.libtorrent4j.FileStorage.FLAG_SYMLINK).non_zero())
            TorrentFileEntry(index, storage.filePath(index), "", storage.fileSize(index), storage.padFileAt(index))
        }
        // Some v2 alignment entries generated by libtorrent intentionally reuse the same internal pad path.
        validateTorrentFiles(entries.filterNot { it.isPad })
        return entries
    }

    private fun matches(info: TorrentInfo, task: TorrentTask): Boolean {
        return matchesHashes(info.infoHashes(), task)
    }

    private fun limits(limit: Int) = load_torrent_limits().apply {
        setMax_buffer_size(limit)
        setMax_decode_depth(32)
        setMax_decode_tokens(200_000)
        setMax_pieces(1_000_000)
        setMax_duplicate_filenames(0)
    }

    private fun readSource(task: TorrentTask): AddTorrentParams {
        val filename = checkNotNull(task.source.fileName)
        require(filename == "source.torrent")
        val bytes = File(disk.taskDir(task.id), filename).inputStream().use { it.readBounded(MAX_TORRENT_BYTES) }
        val vector = Vectors.bytes2byte_vector(bytes)
        val error = error_code()
        val loaded = add_torrent_params.load_torrent_buffer(vector, error, limits(MAX_TORRENT_BYTES))
        if (error.value() == 0) return AddTorrentParams(loaded)
        // Magnets can provide a valid v2 info dictionary before any high-level piece hashes arrive.
        if (task.sourceKind == "magnet" && task.infohashV2 != null) {
            return AddTorrentParams().apply { torrentInfo = TorrentInfo(bytes) }
        }
        throw IllegalStateException("下载引擎无法读取种子清单或分片层。")
    }

    private fun readResume(task: TorrentTask): AddTorrentParams? = runCatching {
        val file = resumeFile(task.id)
        val bytes = android.util.AtomicFile(file).openRead().use { it.readBounded(MAX_RESUME_BYTES) }
        val error = error_code()
        val data = libtorrent.read_resume_data_ex(Vectors.bytes2byte_vector(bytes), error, limits(MAX_RESUME_BYTES))
        if (error.value() != 0) return null
        val params = AddTorrentParams(data)
        params.takeIf { matchesHashes(it.infoHashes, task) }
    }.getOrNull()

    private fun matchesHashes(hashes: org.libtorrent4j.InfoHash, task: TorrentTask): Boolean =
        task.matchesTorrentHashes(
            if (task.infohashV1 != null && hashes.hasV1()) hashes.v1.toHex() else null,
            if (task.infohashV2 != null && hashes.hasV2()) Sha256Hash(hashes.swig().getV2()).toHex() else null,
        )

    private fun settings(): SettingsPack {
        val proxy = network.proxy
        val direct = proxy == null
        return SettingsPack().apply {
            fun bool(key: Bool, value: Boolean) { setBoolean(key.swigValue(), value) }
            fun int(key: IntKey, value: Int) { setInteger(key.swigValue(), value) }
            fun str(key: TextKey, value: String) { setString(key.swigValue(), value) }
            int(IntKey.out_enc_policy, 0)
            int(IntKey.in_enc_policy, 1)
            int(IntKey.allowed_enc_level, 3)
            int(IntKey.max_piece_count, 1_000_000)
            int(IntKey.metadata_token_limit, 200_000)
            int(IntKey.stop_tracker_timeout, 1)
            maxMetadataSize = MAX_TORRENT_BYTES
            uploadRateLimit(prefs.uploadLimitKbps * 1000)
            downloadRateLimit(prefs.downloadLimitKbps * 1000)
            bool(Bool.prefer_rc4, true)
            bool(Bool.announce_to_all_trackers, true)
            bool(Bool.announce_to_all_tiers, true)
            bool(Bool.ssrf_mitigation, true)
            bool(Bool.apply_ip_filter_to_trackers, true)
            bool(Bool.validate_https_trackers, true)
            bool(Bool.auto_sequential, false)
            bool(Bool.enable_lsd, false)
            bool(Bool.enable_dht, direct)
            bool(Bool.enable_upnp, direct)
            bool(Bool.enable_natpmp, direct)
            bool(Bool.prefer_udp_trackers, direct)
            str(TextKey.dht_bootstrap_nodes, if (direct) DHT_BOOTSTRAP_NODES else "")
            // Android 11+ restricts SO_BINDTODEVICE and netlink interface queries for app processes,
            // so direct mode uses standard wildcard listen interfaces and lets Android route traffic.
            if (direct) str(TextKey.listen_interfaces, "0.0.0.0:0,[::]:0")
            if (proxy != null) {
                val type = when {
                    proxy.scheme == "http" && proxy.username.isNotEmpty() -> ProxyType.http_pw
                    proxy.scheme == "http" -> ProxyType.http
                    proxy.username.isNotEmpty() -> ProxyType.socks5_pw
                    else -> ProxyType.socks5
                }
                int(IntKey.proxy_type, type.swigValue())
                int(IntKey.proxy_port, proxy.port)
                str(TextKey.proxy_hostname, proxy.host)
                str(TextKey.proxy_username, proxy.username)
                str(TextKey.proxy_password, proxy.password)
                // 2.1's configured proxy owns the sole proxy-only listen interface; there is no force_proxy setting.
                bool(Bool.proxy_hostnames, true)
                bool(Bool.proxy_peer_connections, true)
                bool(Bool.proxy_tracker_connections, true)
                bool(Bool.proxy_send_host_in_connect, true)
                bool(Bool.anonymous_mode, true)
                bool(Bool.enable_incoming_tcp, false)
                bool(Bool.enable_incoming_utp, false)
                bool(Bool.enable_outgoing_utp, false)
                bool(Bool.socks5_udp_send_local_ep, false)
                str(TextKey.listen_interfaces, "")
            }
        }
    }

    private fun publicAddressFilter(allowFakeIp: Boolean): ip_filter = ip_filter().apply {
        val ranges = listOf(
            "0.0.0.0" to "0.255.255.255", "10.0.0.0" to "10.255.255.255",
            "100.64.0.0" to "100.127.255.255", "127.0.0.0" to "127.255.255.255",
            "169.254.0.0" to "169.254.255.255", "172.16.0.0" to "172.31.255.255",
            "192.0.0.0" to "192.0.0.255", "192.0.2.0" to "192.0.2.255",
            "192.88.99.0" to "192.88.99.255", "192.168.0.0" to "192.168.255.255",
            "198.51.100.0" to "198.51.100.255", "203.0.113.0" to "203.0.113.255",
            "224.0.0.0" to "255.255.255.255",
            "::" to "1fff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", "4000::" to "ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff",
            "2001::" to "2001:1:ffff:ffff:ffff:ffff:ffff:ffff", "2001:db8::" to "2001:db8:ffff:ffff:ffff:ffff:ffff:ffff",
            "2002::" to "2002:ffff:ffff:ffff:ffff:ffff:ffff:ffff",
        )
        val blocked = if (allowFakeIp) ranges else ranges + ("198.18.0.0" to "198.19.255.255")
        for ((from, to) in blocked) {
            val error = error_code()
            val start = address.from_string(from, error)
            check(error.value() == 0)
            val end = address.from_string(to, error)
            check(error.value() == 0)
            add_rule(start, end, 1)
        }
    }
}
