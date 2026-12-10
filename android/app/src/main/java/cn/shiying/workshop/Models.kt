package cn.shiying.workshop

import org.json.JSONArray
import org.json.JSONObject
import cn.shiying.workshop.data.LocalAsset
import java.net.URI
import java.util.Locale
import java.util.UUID

class WorkshopException(message: String, val code: String = "ENGINE", val diagnostic: Diagnostic? = null,
    cause: Throwable? = null) : Exception(message, cause)

data class Diagnostic(
    val stage: String,
    val rawType: String,
    val rawSummary: String,
    val host: String = "",
    val proxyMode: String = "",
    val hasCookies: Boolean? = null,
    val trace: List<String> = emptyList()
) {
    fun toJson(): JSONObject = JSONObject()
        .put("stage", stage).put("rawType", rawType).put("rawSummary", rawSummary)
        .put("host", host).put("proxyMode", proxyMode)
        .put("hasCookies", hasCookies).put("trace", JSONArray(trace))

    companion object {
        fun fromFailure(stage: String, error: Throwable, step: String): Diagnostic {
            val cause = error.cause ?: error
            val type = cause.javaClass.simpleName
            val summary = redactDiagnostic(cause.message.orEmpty()).take(800).ifBlank { type }
            return Diagnostic(stage, type, summary, trace = listOf(step, "异常类型：$type"))
        }

        fun fromJson(value: JSONObject): Diagnostic = Diagnostic(
            value.optString("stage"), value.optString("rawType"), value.optString("rawSummary"),
            value.optString("host"), value.optString("proxyMode"),
            if (value.isNull("hasCookies")) null else value.optBoolean("hasCookies"),
            value.optJSONArray("trace")?.values().orEmpty()
        )
    }
}

fun JSONObject.text(key: String): String? = if (isNull(key)) null else optString(key).ifBlank { null }
fun JSONObject.number(key: String): Long? = if (isNull(key)) null else optLong(key)
fun JSONObject.items(key: String): List<JSONObject> =
    optJSONArray(key)?.let { list -> List(list.length()) { list.getJSONObject(it) } }.orEmpty()
fun newId(): String = UUID.randomUUID().toString()
fun isUuid(value: String): Boolean = runCatching { UUID.fromString(value).toString() == value }.getOrDefault(false)

val FINISHED_JOB_STATES = setOf("completed", "cancelled", "failed")
val ACTIVE_LOCAL_JOB_STATES = setOf("running", "pausing", "cancelling")

enum class OpenCategory(val settingsKey: String, val caption: String, val mime: String) {
    Video("openAppVideo", "视频默认应用", "video/*"),
    Audio("openAppAudio", "音频默认应用", "audio/*"),
    File("openAppFile", "通用文件默认应用", "*/*");

    companion object {
        fun fromAsset(category: String, mime: String): OpenCategory = when {
            category == "file" -> File
            mime.startsWith("video/") -> Video
            mime.startsWith("audio/") -> Audio
            else -> File
        }
    }
}

data class DirectoryTarget(val displayPath: String, val path: String? = displayPath)

data class SourceLink(val url: String, val xPost: Boolean, val video: String? = null) {
    val selectedUrl: String get() = if (video == null) url else "$url/video/$video"
}

private val urlPattern = Regex("""(?i)https?://[^\s<>"，。！？；、]+""")
private val xPath = Regex("""/(?:[^/]+|i/web)/status/([0-9]+)(?:/video/([1-9][0-9]*))?/?""")
private val xHosts = setOf("x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com")

fun extractLinks(text: String): List<SourceLink> = urlPattern.findAll(text).mapNotNull { match ->
    val raw = match.value.trimEnd(')', '.', ',', ']', '}', '’', '”')
    if (raw.length > 8192) return@mapNotNull null
    val uri = runCatching { URI(raw) }.getOrNull() ?: return@mapNotNull null
    val host = uri.host?.lowercase(Locale.ROOT) ?: return@mapNotNull null
    if (uri.userInfo != null || uri.port == 0 || uri.port > 65535) return@mapNotNull null
    val x = host in xHosts
    val post = if (x) xPath.matchEntire(uri.rawPath.orEmpty()) else null
    if (post != null) SourceLink("https://x.com/i/web/status/" + post.groupValues[1], true, post.groups[2]?.value)
    else SourceLink(raw.replaceRange(0, raw.indexOf(':'), uri.scheme.lowercase(Locale.ROOT)), x)
}.distinctBy { it.url }.toList()

fun visibleLink(raw: String): String = runCatching { URI(raw).host.orEmpty() }
    .getOrDefault("网页媒体")

data class PreviewMedia(
    val key: String,
    val title: String,
    val source: SourceLink? = null,
    val localPath: String? = null,
    val details: JSONObject = JSONObject()
) {
    val mediaId get() = details.optString("id")
    val videoId get() = details.text("defaultVideo")
    val audioId get() = details.text("defaultAudio")
    val sourceExt get() = details.text("sourceExt")?.lowercase(Locale.ROOT)

    fun originalFormat(choice: TrackChoice): OriginalFormat {
        val video = details.items("qualities").firstOrNull { it.text("id") == choice.video }
        val audio = details.items("audioTracks").firstOrNull { it.text("id") == choice.audio }
        val primary = video ?: audio
        val trackExt = primary?.text("ext")
        val extension = trackExt ?: sourceExt.takeIf {
            (choice.video ?: choice.audio) == (videoId ?: audioId)
        }
        val sameStream = video != null && choice.video == choice.audio
        return OriginalFormat(extension?.lowercase(Locale.ROOT), video?.text("vcodec"),
            audio?.text("acodec") ?: video?.text("acodec")?.takeIf { sameStream },
            choice.video != null, choice.audio != null, choice.video != null && choice.audio != null && !sameStream,
            audio?.text("ext")?.lowercase(Locale.ROOT))
    }
}

data class TrackChoice(val video: String?, val audio: String?)

internal fun codecFamily(raw: String?): String? {
    val normalized = raw?.lowercase(Locale.ROOT) ?: return null
    if (normalized == "mp4a.69" || normalized == "mp4a.6b") return "mp3"
    return when (val prefix = normalized.substringBefore('.')) {
        "none", "unknown", "" -> null
        "avc1", "avc3" -> "h264"
        "hev1", "hvc1" -> "hevc"
        "vp09" -> "vp9"
        "vp08" -> "vp8"
        "av01" -> "av1"
        "mp4a" -> "aac"
        else -> prefix
    }
}

internal fun codecLabel(raw: String?): String = when (val codec = codecFamily(raw)) {
    "h264" -> "H.264"
    "hevc" -> "H.265"
    "opus" -> "Opus"
    "vorbis" -> "Vorbis"
    null -> "编码未知"
    else -> codec.uppercase(Locale.ROOT)
}

data class OriginalFormat(val extension: String?, val videoCodec: String?, val audioCodec: String?,
    val hasVideo: Boolean, val hasAudio: Boolean, val separate: Boolean = false, val audioExtension: String? = null) {
    val sourceLabel: String get() = listOfNotNull(
        extension?.let { ".$it" } ?: "原后缀未知",
        listOfNotNull(codecLabel(videoCodec).takeIf { hasVideo }, codecLabel(audioCodec).takeIf { hasAudio })
            .joinToString(" / ").takeIf { it.isNotEmpty() }
    ).joinToString(" · ")

    // Mirrors the shared source-copy muxer choice when extractor metadata is available.
    val outputExtension: String? get() {
        val video = codecFamily(videoCodec)
        val audio = codecFamily(audioCodec)
        val webmAudio = !hasAudio || audio in setOf("vorbis", "opus")
        if (extension == "webm" && (!hasVideo || video in setOf("vp8", "vp9", "av1")) && webmAudio) return "webm"
        if (hasVideo) {
            if (extension == "mkv") return "mkv"
            val mp4Audio = !hasAudio || audio in setOf("aac", "mp3", "alac")
            if (extension in setOf("mp4", "m4v", "mov")) {
                if (!separate || (video in setOf("h264", "hevc", "av1", "mpeg4") && mp4Audio)) return extension
            }
            if (!separate && extension in setOf("avi", "ts", "gif", "ogg")) return extension
            if (video == null || (hasAudio && audio == null)) return null
            if (extension == null && video == "h264" && (!hasAudio || audio == "aac")) return "mp4"
            return "mkv"
        }
        if (!hasAudio) return null
        if (extension in setOf("m4a", "mov", "mp4", "mka", "mp3", "aac", "wav", "flac", "ogg", "opus", "aiff", "aif")) {
            return extension
        }
        return when (audio) { null -> null; "aac" -> "m4a"; else -> "mka" }
    }

    val compatibility: String get() = when {
        outputExtension == null -> "保存时会检查轨道并确定后缀。"
        outputExtension == "mp4" && codecFamily(videoCodec) == "h264" &&
            (!hasAudio || codecFamily(audioCodec) == "aac") -> "大多数手机和播放器都能打开。"
        outputExtension in setOf("m4a", "mp3") -> "大多数音乐播放器都能打开。"
        !hasVideo -> "若播放器打不开，可选 MP3 或 M4A。"
        else -> "若播放器打不开，可选通用高清 MP4。"
    }
}

enum class QueueSection(val label: String) {
    Downloads("下载与转换"), Parses("解析记录"), Torrents("磁力");

    companion object {
        fun forKind(kind: String) = if (kind in setOf("parse", "extract", "probe_url", "probe_file")) Parses else Downloads
    }
}

internal fun startsWithMagnet(text: String): Boolean = text.trimStart().startsWith("magnet:?", ignoreCase = true)

private val magnetLink = Regex(
    """(?:^|[\s\p{Ps}\p{Pi}：:“‘「『<])(?<link>magnet:\?[^\s\p{Pe}\p{Pf}“”‘’<>"'，。；！？、]+)""",
    RegexOption.IGNORE_CASE,
)

internal fun extractMagnetLink(text: String): String? {
    val trimmed = text.trim()
    if (startsWithMagnet(trimmed) && trimmed.none { it.isWhitespace() } && trimmed.length <= 8192 &&
        isValidMagnetLink(trimmed)) return trimmed
    val webRanges = urlPattern.findAll(trimmed).map { it.range }.toList()
    return magnetLink.findAll(trimmed).mapNotNull { match ->
        val link = match.groups["link"]
        link?.takeUnless { candidate -> webRanges.any { candidate.range.first in it } }
            ?.value?.trimEnd(',', ';', '.')
    }.firstOrNull(::isValidMagnetLink)
}

private fun isValidMagnetLink(value: String): Boolean =
    runCatching { cn.shiying.workshop.torrent.parseMagnet(value) }.isSuccess

internal fun matchesSearch(query: String, vararg fields: String?): Boolean =
    query.isBlank() || query.trim().split(searchWords).all { word ->
        fields.any { it?.contains(word, ignoreCase = true) == true }
    }

private val searchWords = Regex("\\s+")
internal fun redactSearchLink(url: String): String = url.substringBefore('?').substringBefore('#')

enum class LibrarySort(val label: String) {
    Newest("最新保存"), Oldest("最早保存"), Largest("文件从大到小"), Smallest("文件从小到大"), Name("名称 A→Z");

    fun apply(assets: List<LocalAsset>): List<LocalAsset> {
        val newest = compareByDescending<LocalAsset> { it.created }
        val order = when (this) {
            Newest -> newest
            Oldest -> compareBy { it.created }
            Largest -> compareByDescending<LocalAsset> { it.size }.then(newest)
            Smallest -> compareBy<LocalAsset> { it.size }.then(newest)
            Name -> compareBy<LocalAsset> { it.name.lowercase(Locale.ROOT) }.then(newest)
        }
        return assets.sortedWith(order.thenBy { it.id })
    }
}

data class Preset(val id: String, val name: String, val description: String, val specs: List<ParameterSpec>)

internal fun Preset.readAdvanced(fields: Map<String, String>): Map<String, Long> {
    val values = specs.mapNotNull { spec ->
        fields[spec.key]?.takeIf { it.isNotBlank() }?.let { spec.key to spec.read(it) }
    }.toMap()
    if ("endMs" in values && "durationMs" in values) {
        throw WorkshopException("结束时间和片段时长只能填一个。")
    }
    if (values["endMs"]?.let { it <= (values["startMs"] ?: 0L) } == true) {
        throw WorkshopException("结束时间要晚于开始时间。")
    }
    return values
}

data class ParameterSpec(val key: String, val title: String, val min: Long, val max: Long?, val default: Long?) {
    fun read(raw: String): Long {
        val number = raw.trim().toLongOrNull()
        if (number == null || number < min || max?.let { number > it } == true) {
            val range = if (max == null) "$min 以上" else "$min 到 $max 之间"
            throw WorkshopException("请检查$title，填写" + range + "的整数。")
        }
        return number
    }
}

fun loadPresets(document: JSONObject): List<Preset> {
    val specs = document.getJSONObject("advanced")
    return document.items("presets").map { p ->
        val advanced = p.getJSONArray("advanced")
        val fields = List(advanced.length()) {
            val key = advanced.getString(it)
            val base = specs.getJSONObject(key)
            val limit = p.getJSONObject("limits").optJSONObject(key)
            val title = if (key == "fps") "帧率 (FPS)" else base.getString("title")
            ParameterSpec(key, title, limit?.number("minimum") ?: base.getLong("minimum"),
                limit?.number("maximum") ?: base.number("maximum"), p.getJSONObject("defaults").number(key))
        }
        val id = p.getString("id")
        val description = when (id) {
            "mp4_hd" -> "兼容的轨道直接保留，默认最高 1080p、60 FPS。"
            "source_copy" -> "保留所选轨道的原始编码，按轨道选择兼容的保存后缀。"
            else -> p.getString("description")
        }
        Preset(id, p.getString("name"), description, fields)
    }
}

fun JSONArray.values(): List<String> = List(length()) { optString(it) }

fun stateLabel(state: String): String = when (state) {
    "queued" -> "排队中"
    "probing", "parsing", "extracting", "extract" -> "正在解析"
    "download", "downloading" -> "正在下载"
    "probe" -> "正在检查媒体"
    "waiting_convert" -> "等待转换"
    "convert", "converting" -> "正在转格式"
    "publish", "publishing" -> "正在保存"
    "running" -> "正在准备"
    "pausing" -> "正在暂停"
    "cancelling" -> "正在取消"
    "paused" -> "已暂停"
    "retry_wait" -> "等待重试"
    "needs_attention", "blocked" -> "需要处理"
    "failed" -> "处理失败"
    "completed" -> "已完成"
    "cancelled" -> "已取消"
    else -> "等待更新"
}
