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
import java.net.ProxySelector
import java.net.URI
import java.util.concurrent.TimeUnit

const val PROJECT_URL = "https://github.com/bielit/zhicun"
const val RELEASES_URL = "$PROJECT_URL/releases"
const val LATEST_RELEASE_API = "https://api.github.com/repos/bielit/zhicun/releases/latest"
private const val MAX_RELEASE_BYTES = 256 * 1024
private val VERSION_REGEX = Regex(
    "[vV]?([0-9]{1,10}(?:\\.[0-9]{1,10}){1,3})" +
        "(?:-([0-9A-Za-z-]+(?:\\.[0-9A-Za-z-]+)*))?" +
        "(?:\\+[0-9A-Za-z-]+(?:\\.[0-9A-Za-z-]+)*)?"
)
private val RELEASE_PATH = Regex("/bielit/zhicun/releases(?:/[A-Za-z0-9._~+\\-]+)*/?")

data class UpdateCheckResult(
    val currentVersion: String,
    val latestVersion: String,
    val hasUpdate: Boolean,
    val publishedDate: String,
    val notes: String,
    val releaseUrl: String,
    val projectUrl: String = PROJECT_URL,
)

private data class ReleaseVersion(val parts: List<Int>, val suffix: List<String>)

private fun parseReleaseVersion(value: String?): ReleaseVersion? {
    val match = VERSION_REGEX.matchEntire(value.orEmpty().trim()) ?: return null
    val parts = match.groupValues[1].split('.').map { it.toIntOrNull() ?: return null }
    val suffix = match.groups[2]?.value?.split('.').orEmpty()
    if (suffix.any { identifier ->
        identifier.all { it in '0'..'9' } &&
            (identifier.toIntOrNull() == null || identifier.length > 1 && identifier.startsWith('0'))
    }) return null
    return ReleaseVersion(parts, suffix)
}

internal fun parseVersionTuple(value: String?): List<Int> {
    val parts = parseReleaseVersion(value)?.parts ?: return emptyList()
    return parts + List((3 - parts.size).coerceAtLeast(0)) { 0 }
}

internal fun isNewerVersion(latest: String?, current: String?): Boolean {
    val (latestParts, latestSuffix) = parseReleaseVersion(latest) ?: return false
    val (currentParts, currentSuffix) = parseReleaseVersion(current) ?: return false
    val width = maxOf(latestParts.size, currentParts.size)
    for (index in 0 until width) {
        val left = latestParts.getOrElse(index) { 0 }
        val right = currentParts.getOrElse(index) { 0 }
        if (left != right) return left > right
    }
    if (latestSuffix.isEmpty() || currentSuffix.isEmpty()) {
        return latestSuffix.isEmpty() && currentSuffix.isNotEmpty()
    }
    for ((left, right) in latestSuffix.zip(currentSuffix)) {
        if (left == right) continue
        val leftNumber = left.toIntOrNull()?.takeIf { left.all { ch -> ch in '0'..'9' } }
        val rightNumber = right.toIntOrNull()?.takeIf { right.all { ch -> ch in '0'..'9' } }
        return when {
            leftNumber != null && rightNumber != null -> leftNumber > rightNumber
            leftNumber != null -> false
            rightNumber != null -> true
            else -> left > right
        }
    }
    return latestSuffix.size > currentSuffix.size
}

internal fun safeReleaseUrl(value: String?): String {
    val text = value.orEmpty().trim()
    if (text.isEmpty()) return RELEASES_URL
    val uri = runCatching { URI(text) }.getOrNull() ?: return RELEASES_URL
    val path = uri.rawPath.orEmpty()
    return if (uri.scheme.equals("https", ignoreCase = true) &&
        uri.rawAuthority?.lowercase() in setOf("github.com", "github.com:443") &&
        RELEASE_PATH.matches(path) && path.split('/').none { it == "." || it == ".." }) text else RELEASES_URL
}

internal fun summarizeReleaseNotes(body: String?, limit: Int = 360): String {
    val text = body.orEmpty().lineSequence().map(String::trim).filter(String::isNotEmpty).joinToString("\n")
    return if (text.length <= limit) text else text.take(limit).trimEnd() + "…"
}

internal fun parseLatestReleaseJson(rawJson: String, currentVersion: String): UpdateCheckResult {
    val obj = runCatching { JSONObject(rawJson) }.getOrNull()
        ?: throw WorkshopException("更新信息解析失败，请稍后重试。")
    val tag = obj.optString("tag_name").ifBlank { obj.optString("name") }.trim()
    if (parseReleaseVersion(tag) == null) {
        throw WorkshopException("未能识别最新版本号，请打开项目主页查看。")
    }
    val published = obj.optString("published_at").take(10)
    return UpdateCheckResult(
        currentVersion = currentVersion.trim().trimStart('v', 'V'),
        latestVersion = tag.trimStart('v', 'V'),
        hasUpdate = isNewerVersion(tag, currentVersion),
        publishedDate = published,
        notes = summarizeReleaseNotes(obj.optString("body")),
        releaseUrl = safeReleaseUrl(obj.optString("html_url")),
    )
}

internal fun releaseHttpClient(proxy: ProxySettings, systemSelector: () -> ProxySelector): OkHttpClient {
    val builder = OkHttpClient.Builder()
        .connectTimeout(8, TimeUnit.SECONDS)
        .readTimeout(8, TimeUnit.SECONDS)
        .callTimeout(10, TimeUnit.SECONDS)
        .followSslRedirects(false)
    if (proxy.address.isNotBlank()) {
        val uri = proxy.endpoint()
        val type = if (uri.scheme.startsWith("socks")) Proxy.Type.SOCKS else Proxy.Type.HTTP
        if (type == Proxy.Type.SOCKS && proxy.username.isNotBlank()) {
            throw WorkshopException("检查更新暂不支持带用户名和密码的 SOCKS5 代理，请使用系统代理或 HTTP 代理。")
        }
        builder.proxy(Proxy(type, InetSocketAddress.createUnresolved(uri.host, uri.port)))
        if (proxy.username.isNotBlank() && type == Proxy.Type.HTTP) {
            val credential = Credentials.basic(proxy.username, proxy.password)
            builder.proxyAuthenticator { _, response ->
                if (response.request.header("Proxy-Authorization") != null) null
                else response.request.newBuilder().header("Proxy-Authorization", credential).build()
            }
        }
    } else {
        builder.proxySelector(systemSelector())
    }
    return builder.build()
}

fun checkLatestRelease(currentVersion: String, proxy: ProxySettings, resolver: ProxyResolver): UpdateCheckResult {
    val client = releaseHttpClient(proxy, resolver::selector)
    val request = Request.Builder()
        .url(LATEST_RELEASE_API)
        .header("Accept", "application/vnd.github+json")
        .header("User-Agent", "Zhicun/${currentVersion.ifBlank { "0.0.0" }}")
        .get()
        .build()
    try {
        client.newCall(request).execute().use { response ->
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
