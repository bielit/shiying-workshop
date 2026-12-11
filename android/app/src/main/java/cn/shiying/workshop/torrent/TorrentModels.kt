package cn.shiying.workshop.torrent

import cn.shiying.workshop.DownloadDestination

data class TorrentPreferences(
    val wifiOnly: Boolean = true,
    val seedMode: String = "stop",
    val shareRatio: Double = 1.0,
    val seedMinutes: Int = 30,
    val uploadLimitKbps: Int = 1500,
    val downloadLimitKbps: Int = 0,
    val useProxy: Boolean = false,
    val trackers: List<String> = emptyList(),
    val trackersUpdatedAt: Long? = null,
)

data class TorrentNetworkPolicy(
    val proxy: TorrentProxy?,
    val extraTrackers: List<String>,
    val allowFakeIp: Boolean = false,
) {
    val usingProxy get() = proxy != null
}

data class TorrentSource(
    val magnet: String? = null,
    val fileName: String? = null,
    val trackers: List<String> = emptyList(),
) {
    // Tracker paths may contain private passkeys.
    override fun toString() = "TorrentSource"
}

data class TorrentTaskPolicy(
    val seedMode: String,
    val shareRatio: Double,
    val seedMinutes: Int,
    val manifest: Boolean = false,
    val verified: Boolean = false,
)

data class TorrentTask(
    val id: String,
    val sourceKind: String,
    val title: String,
    val source: TorrentSource,
    val policy: TorrentTaskPolicy,
    val infohashV1: String? = null,
    val infohashV2: String? = null,
    val contentState: String = "metadata",
    val shareState: String = "none",
    val userIntent: String = "run",
    val destination: DownloadDestination? = null,
    val sequential: Boolean = false,
    val isPrivate: Boolean = false,
    val isMultiFile: Boolean = false,
    val pieceLength: Int = 0,
    val totalBytes: Long = 0,
    val selectedBytes: Long = 0,
    val downloadedBytes: Long = 0,
    val uploadedBytes: Long = 0,
    val seedingSeconds: Double = 0.0,
    val errorCode: String? = null,
    val errorMessage: String? = null,
    val createdAt: Long = System.currentTimeMillis(),
    val updatedAt: Long = createdAt,
)

internal fun TorrentTask.isTorrentWorkEligible(): Boolean =
    contentState in setOf("metadata", "queued", "downloading", "publishing") ||
        contentState == "published" && shareState == "seeding"

internal fun TorrentTask.contentStateAfterPause(): String =
    if (contentState in setOf("downloading", "publishing")) "queued" else contentState

internal fun TorrentTask.contentStateAfterResume(): String? = when {
    contentState == "failed" && errorCode == "download" && policy.manifest && userIntent != "cancel" -> "queued"
    userIntent == "pause" && isTorrentWorkEligible() -> contentState
    else -> null
}

internal fun TorrentTask.matchesTorrentHashes(v1: String?, v2: String?): Boolean =
    (infohashV1 == null || infohashV1 == v1) && (infohashV2 == null || infohashV2 == v2)

internal fun TorrentTask.mergeProgress(sample: TorrentTask, force: Boolean = false): TorrentTask? {
    val downloaded = maxOf(downloadedBytes, sample.downloadedBytes).coerceIn(0, selectedBytes)
    val uploaded = maxOf(uploadedBytes, sample.uploadedBytes)
    val seeded = maxOf(seedingSeconds, sample.seedingSeconds)
    if (!force && downloaded == downloadedBytes && uploaded == uploadedBytes && seeded == seedingSeconds) return null
    return copy(downloadedBytes = downloaded, uploadedBytes = uploaded, seedingSeconds = seeded, updatedAt = sample.updatedAt)
}

data class TorrentFileEntry(
    val fileIndex: Int,
    val relPath: String,
    val normKey: String,
    val sizeBytes: Long,
    val isPad: Boolean = false,
    val selected: Boolean = false,
)

data class TorrentCollection(
    val id: String,
    val taskId: String?,
    val title: String,
    val displayFolder: String,
    val folderUri: String?,
    val fileCount: Int,
    val totalBytes: Long,
    val status: String = "ok",
    val createdAt: Long = System.currentTimeMillis(),
)

data class TorrentAssetFile(
    val id: String,
    val collectionId: String,
    val fileIndex: Int,
    val relPath: String,
    val uri: String,
    val mime: String,
    val sizeBytes: Long,
    val sha256: String,
    val status: String = "ok",
)

data class TorrentLiveStats(
    val downloadRate: Int = 0,
    val uploadRate: Int = 0,
    val numPeers: Int = 0,
    val numSeeds: Int = 0,
    val listPeers: Int = 0,
    val handshakedPeers: Int = 0,
    val workingTrackers: Int = 0,
    val dhtNodes: Long = 0,
    val wantedDone: Long = 0,
    val wantedTotal: Long = 0,
    val wifiPaused: Boolean = false,
    val usingProxy: Boolean = false,
)

data class TorrentDiagnosisItem(val title: String, val detail: String, val level: String)
data class TorrentDiagnosisReport(val items: List<TorrentDiagnosisItem>, val summary: String, val level: String)

data class ParsedMagnet(
    val uri: String,
    val title: String,
    val infohashV1: String?,
    val infohashV2: String?,
    val trackers: List<String>,
)

data class ParsedTorrent(
    val infohashV1: String?,
    val infohashV2: String?,
    val title: String,
    val isPrivate: Boolean,
    val isMultiFile: Boolean,
    val pieceLength: Int,
    val files: List<TorrentFileEntry>,
    val trackers: List<String>,
    val safeTorrentBytes: ByteArray,
)

enum class TorrentNetwork { WIFI, MOBILE, OTHER, OFFLINE }
