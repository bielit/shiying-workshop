package cn.shiying.workshop

import org.json.JSONArray
import org.json.JSONObject
import java.net.URI
import java.util.Locale

const val DEFAULT_FILE_FOLDER = "Download/拾影工坊"
const val DOWNLOAD_VIEW_ACTION = "android.intent.action.VIEW"

data class FilePreview(val url: String, val filename: String, val size: Long?, val parallel: Boolean)

data class SavedDownloadPath(val id: String, val name: String, val path: String, val display: String = path) {
    fun toJson(): JSONObject = JSONObject().put("id", id).put("name", name).put("path", path).put("display", display)
}

data class SuffixRule(val id: String, val name: String, val extensions: List<String>,
    val targetPath: String = "", val subfolder: String = "", val targetDisplay: String = "") {
    fun toJson(): JSONObject = JSONObject().put("id", id).put("name", name).put("extensions", JSONArray(extensions))
        .put("targetPath", targetPath).put("subfolder", subfolder).put("targetDisplay", targetDisplay)
}

data class DownloadDestination(val path: String, val subfolder: String, val display: String,
    val rule: String? = null) {
    fun toJson(): JSONObject = JSONObject().put("path", path).put("subfolder", subfolder).put("display", display)
    companion object {
        fun fromJson(json: JSONObject) = DownloadDestination(
            json.getString("path"), json.optString("subfolder"), json.getString("display"))
    }
}

val defaultDownloadPaths = listOf(SavedDownloadPath("default", "默认下载目录", DEFAULT_FILE_FOLDER))
val defaultSuffixRules = listOf(
    "压缩包" to "zip rar 7z tar gz bz2 xz",
    "安装包" to "apk xapk apks exe msi dmg",
    "文档" to "pdf doc docx xls xlsx ppt pptx txt md epub csv",
    "图片" to "jpg jpeg png webp gif bmp svg ico",
    "音频" to "mp3 m4a flac wav ogg aac",
    "视频" to "mp4 mkv webm mov avi flv",
    "其他" to "*"
).mapIndexed { index, (name, extensions) -> SuffixRule("builtin-$index", name, extensions.split(' '), subfolder = name) }

fun downloadThreads(settings: Map<String, String>): Int = settings["downloadThreads"]?.toIntOrNull()?.coerceIn(1, 8) ?: 4
fun downloadRetries(settings: Map<String, String>): Int = settings["downloadRetries"]?.toIntOrNull()?.coerceIn(0, 10) ?: 5

private fun <T> rows(raw: String?, defaults: List<T>, read: (JSONObject) -> T): List<T> {
    if (raw == null) return defaults
    return runCatching { JSONArray(raw).let { data -> List(data.length()) { read(data.getJSONObject(it)) } } }
        .getOrDefault(defaults)
}

fun savedDownloadPaths(settings: Map<String, String>): List<SavedDownloadPath> =
    rows(settings["savedPathsJson"], defaultDownloadPaths) {
        val path = it.getString("path")
        SavedDownloadPath(it.getString("id"), it.getString("name"), path, it.optString("display", path))
    }

fun suffixRules(settings: Map<String, String>): List<SuffixRule> = rows(settings["suffixRulesJson"], defaultSuffixRules) {
    SuffixRule(it.getString("id"), it.getString("name"), it.getJSONArray("extensions").values(),
        it.optString("targetPath"), it.optString("subfolder"), it.optString("targetDisplay"))
}

fun filenameExtension(name: String): String {
    val i = name.lastIndexOf('.')
    return if (i > 0) name.substring(i + 1).lowercase(Locale.ROOT) else ""
}

fun folderSegments(raw: String): List<String> {
    if (raw.isBlank()) return emptyList()
    val parts = raw.split('/')
    require(parts.none { it.isBlank() || it == "." || it == ".." || it.endsWith('.') || it.endsWith(' ') ||
        it.any { c -> c.isISOControl() || c in "\\:*?\"<>|" } }) { "请填写有效的目录名称。" }
    return parts
}

fun publicDownloadPath(raw: String): String {
    val supplied = raw.trim().trimEnd('/')
    val relative = if (supplied == "Download" || supplied.startsWith("Download/")) supplied
        else listOf("Download", supplied).filter { it.isNotBlank() }.joinToString("/")
    return folderSegments(relative).joinToString("/")
}

fun defaultDownloadPath(settings: Map<String, String>): SavedDownloadPath =
    savedDownloadPaths(settings).firstOrNull { it.id == (settings["savedPathId"] ?: "default") }
        ?: defaultDownloadPaths.first()

fun resolveFileDestination(filename: String, settings: Map<String, String>, overrideId: String? = null): DownloadDestination {
    val paths = savedDownloadPaths(settings).associateBy { it.id }
    val default = defaultDownloadPath(settings)
    val override = overrideId?.let { paths.getValue(it) }
    val ext = filenameExtension(filename)
    val rules = if (override == null && settings["autoSortBySuffix"] != "false") suffixRules(settings) else emptyList()
    val rule = rules.firstOrNull { ext in it.extensions } ?: rules.firstOrNull { "*" in it.extensions }
    val target = rule?.targetPath.orEmpty()
    val base = override ?: paths[target] ?: if (target.isBlank()) default else
        if (target.startsWith("content://")) SavedDownloadPath("", "", target,
            rule?.targetDisplay?.ifBlank { target } ?: target)
        else SavedDownloadPath("", "", publicDownloadPath(target))
    val child = folderSegments(rule?.subfolder.orEmpty()).joinToString("/")
    val display = if (child.isEmpty()) base.display else base.display.trimEnd('/') + "/" + child
    return DownloadDestination(base.path, child, display, rule?.name)
}

fun directDownloadUrl(value: String): String? {
    val raw = value.trim()
    if (raw.length !in 1..8192 || raw.any { it.isWhitespace() || it.isISOControl() || it == '\\' }) return null
    val uri = runCatching { URI(raw) }.getOrNull() ?: return null
    val scheme = uri.scheme?.lowercase(Locale.ROOT)
    if (scheme !in setOf("http", "https") || uri.host.isNullOrBlank() || uri.rawUserInfo != null ||
        uri.port == 0 || uri.port > 65535) return null
    return raw.replaceRange(0, raw.indexOf(':'), checkNotNull(scheme))
}

fun viewDownloadUrl(action: String?, data: String?): String? =
    if (action == DOWNLOAD_VIEW_ACTION) data?.let(::directDownloadUrl) else null

fun looksLikeDirectDownload(url: String): Boolean {
    val name = runCatching { URI(url).path.substringAfterLast('/') }.getOrDefault("")
    return defaultSuffixRules.any { filenameExtension(name) in it.extensions }
}
