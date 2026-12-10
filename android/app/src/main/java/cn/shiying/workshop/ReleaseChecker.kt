package cn.shiying.workshop

import cn.shiying.workshop.engine.ProxyResolver
import cn.shiying.workshop.engine.ProxySettings
import okhttp3.Credentials
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.net.InetSocketAddress
import java.net.Proxy
import java.net.URI
import java.util.concurrent.TimeUnit

const val PROJECT_URL = "https://github.com/bielit/shiying-workshop"
const val RELEASES_URL = "$PROJECT_URL/releases"
const val LATEST_RELEASE_API = "https://api.github.com/repos/bielit/shiying-workshop/releases/latest"
private const val MAX_RELEASE_BYTES = 256 * 1024
private val VERSION_REGEX = Regex("^\\s*[vV]?(\\d+(?:\\.\\d+){1,3})")

data class UpdateCheckResult(
    val currentVersion: String,
    val latestVersion: String,
    val hasUpdate: Boolean,
    val publishedDate: String,
    val notes: String,
    val releaseUrl: String,
    val projectUrl: String = PROJECT_URL,
)

internal fun parseVersionTuple(value: String?): List<Int> {
    val match = VERSION_REGEX.find(value.orEmpty()) ?: return emptyList()
    val parts = match.groupValues[1].split('.').mapNotNull { it.toIntOrNull() }.toMutableList()
    if (parts.isEmpty()) return emptyList()
    while (parts.size < 3) parts.add(0)
    return parts
}

internal fun isNewerVersion(latest: String?, current: String?): Boolean {
    val latestParts = parseVersionTuple(latest)
    val currentParts = parseVersionTuple(current)
    if (latestParts.isEmpty() || currentParts.isEmpty()) return false
    val width = maxOf(latestParts.size, currentParts.size)
    for (index in 0 until width) {
        val left = latestParts.getOrElse(index) { 0 }
        val right = currentParts.getOrElse(index) { 0 }
        if (left != right) return left > right
    }
    return false
}

internal fun safeReleaseUrl(value: String?): String {
    val text = value.orEmpty().trim()
    if (text.isEmpty()) return RELEASES_URL
    val uri = runCatching { URI(text) }.getOrNull() ?: return RELEASES_URL
    return if (uri.scheme == "https" && uri.host == "github.com" &&
        uri.rawPath?.startsWith("/bielit/shiying-workshop/") == true) text else RELEASES_URL
}

internal fun summarizeReleaseNotes(body: String?, limit: Int = 360): String {
    val text = body.orEmpty().lineSequence().map(String::trim).filter(String::isNotEmpty).joinToString("\n")
    return if (text.length <= limit) text else text.take(limit).trimEnd() + "…"
}

internal fun parseLatestReleaseJson(rawJson: String, currentVersion: String): UpdateCheckResult {
    val obj = runCatching { JSONObject(rawJson) }.getOrNull()
        ?: throw WorkshopException("更新信息解析失败，请稍后重试。")
    val tag = obj.optString("tag_name").ifBlank { obj.optString("name") }.trim()
    val latest = tag.trimStart('v', 'V').trim()
    if (parseVersionTuple(latest).isEmpty()) {
        throw WorkshopException("未能识别最新版本号，请打开项目主页查看。")
    }
    val published = obj.optString("published_at").take(10)
    return UpdateCheckResult(
        currentVersion = currentVersion.trimStart('v', 'V').trim(),
        latestVersion = latest,
        hasUpdate = isNewerVersion(latest, currentVersion),
        publishedDate = published,
        notes = summarizeReleaseNotes(obj.optString("body")),
        releaseUrl = safeReleaseUrl(obj.optString("html_url")),
    )
}

fun checkLatestRelease(currentVersion: String, proxy: ProxySettings, resolver: ProxyResolver): UpdateCheckResult {
    val builder = OkHttpClient.Builder()
        .connectTimeout(8, TimeUnit.SECONDS)
        .readTimeout(8, TimeUnit.SECONDS)
        .callTimeout(10, TimeUnit.SECONDS)
    if (proxy.address.isNotBlank()) {
        val uri = proxy.endpoint()
        val type = if (uri.scheme.startsWith("socks")) Proxy.Type.SOCKS else Proxy.Type.HTTP
        builder.proxy(Proxy(type, InetSocketAddress.createUnresolved(uri.host, uri.port)))
        if (proxy.username.isNotBlank() && type == Proxy.Type.HTTP) {
            val credential = Credentials.basic(proxy.username, proxy.password)
            builder.proxyAuthenticator { _, response ->
                if (response.request.header("Proxy-Authorization") != null) null
                else response.request.newBuilder().header("Proxy-Authorization", credential).build()
            }
        }
    } else {
        builder.proxySelector(resolver.selector())
    }
    val request = Request.Builder()
        .url(LATEST_RELEASE_API)
        .header("Accept", "application/vnd.github+json")
        .header("User-Agent", "ShiyingWorkshop/${currentVersion.ifBlank { "0.0.0" }}")
        .get()
        .build()
    try {
        builder.build().newCall(request).execute().use { response ->
            if (response.code == 404) {
                throw WorkshopException("暂未找到已发布的线上版本，请打开项目主页查看。")
            }
            if (!response.isSuccessful) {
                throw WorkshopException("更新服务器暂时不可用（状态 ${response.code}），请稍后重试。")
            }
            val body = response.body ?: throw WorkshopException("更新信息为空，请稍后重试。")
            val output = ByteArrayOutputStream()
            val buffer = ByteArray(8192)
            body.byteStream().use { input ->
                while (true) {
                    val read = input.read(buffer)
                    if (read <= 0) break
                    if (output.size() + read > MAX_RELEASE_BYTES) {
                        throw WorkshopException("更新信息体积异常，请直接打开项目主页查看。")
                    }
                    output.write(buffer, 0, read)
                }
            }
            return parseLatestReleaseJson(output.toString(Charsets.UTF_8.name()), currentVersion)
        }
    } catch (e: WorkshopException) {
        throw e
    } catch (_: Exception) {
        throw WorkshopException("暂时无法连接更新服务器，请检查网络或代理设置，也可以直接打开项目主页查看。")
    }
}
