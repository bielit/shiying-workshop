package cn.shiying.workshop

import org.json.JSONArray
import org.json.JSONObject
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
}

data class TrackChoice(val video: String?, val audio: String?)

data class Preset(val id: String, val name: String, val description: String, val specs: List<ParameterSpec>)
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
            ParameterSpec(key, base.getString("title"), limit?.number("minimum") ?: base.getLong("minimum"),
                limit?.number("maximum") ?: base.number("maximum"), p.getJSONObject("defaults").number(key))
        }
        Preset(p.getString("id"), p.getString("name"), p.getString("description"), fields)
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
