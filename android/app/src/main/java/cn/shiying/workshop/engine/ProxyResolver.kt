package cn.shiying.workshop.engine

import android.content.Context
import android.net.ConnectivityManager
import android.net.Uri
import cn.shiying.workshop.WorkshopException
import cn.shiying.workshop.torrent.TorrentSystemProxy
import org.json.JSONObject
import java.net.InetSocketAddress
import java.net.Proxy
import java.net.ProxySelector
import java.net.SocketAddress
import java.net.URI
import java.util.Locale

data class ProxySettings(val address: String = "", val username: String = "", val password: String = "") {
    fun endpoint(): URI {
        val source = address.trim().trimEnd('/').let { if ("://" in it) it else "http://$it" }
        val uri = if (address.any { it.isISOControl() }) null else runCatching { URI(source) }.getOrNull()
        val scheme = uri?.scheme?.lowercase(Locale.ROOT)
        if (uri == null || scheme !in setOf("http", "socks5", "socks5h") || uri.host == null ||
            uri.port !in 1..65535 || uri.rawUserInfo != null || '%' in uri.rawAuthority ||
            !uri.rawPath.isNullOrEmpty() ||
            uri.rawQuery != null || uri.rawFragment != null) {
            throw WorkshopException("请填写代理地址和端口，例如 127.0.0.1:7890。")
        }
        if (password.isNotEmpty() && username.isBlank()) throw WorkshopException("请填写代理用户名。")
        if (username.any { it == ':' || it.isISOControl() } || password.any { it.isISOControl() }) {
            throw WorkshopException("请检查代理用户名和密码。")
        }
        return URI("$scheme://${uri.rawAuthority}")
    }

    fun workerPayload(): JSONObject {
        if (address.isBlank()) return JSONObject().put("mode", "system")
        val uri = endpoint()
        val auth = if (username.isBlank()) "" else Uri.encode(username) + ":" + Uri.encode(password) + "@"
        return JSONObject().put("mode", "manual").put("url", uri.scheme + "://" + auth + uri.rawAuthority)
    }
}

class ProxyResolver(context: Context) {
    private val connectivity = context.getSystemService(ConnectivityManager::class.java)

    fun torrentStaticProxy(): TorrentSystemProxy {
        val proxy = connectivity.defaultProxy ?: return TorrentSystemProxy()
        return TorrentSystemProxy(proxy.host, proxy.port, proxy.pacFileUrl?.toString()?.isNotBlank() == true)
    }

    fun select(uri: URI): Proxy {
        val system = connectivity.defaultProxy
        val pac = system?.pacFileUrl?.toString()?.isNotBlank() == true
        val answers = try {
            ProxySelector.getDefault()?.select(uri).orEmpty()
        } catch (e: Exception) {
            if (pac) throw WorkshopException("系统代理暂时无法决定走哪条线路，请检查代理设置。", "PAC")
            emptyList()
        }
        val ignored = system?.exclusionList.orEmpty().any { pattern ->
            val host = uri.host.orEmpty().lowercase(Locale.ROOT)
            val wildcard = pattern.lowercase(Locale.ROOT)
            host == wildcard || (wildcard.startsWith("*.") && host.endsWith(wildcard.drop(1)))
        }
        if (ignored) return Proxy.NO_PROXY
        val first = answers.firstOrNull()
        if (first != null && (first != Proxy.NO_PROXY || pac || system?.host.isNullOrBlank())) return first
        if (pac) throw WorkshopException("系统代理暂时无法决定走哪条线路，请检查代理设置。", "PAC")
        val host = system?.host
        val port = system?.port ?: 0
        return if (!host.isNullOrBlank() && port in 1..65535) {
            Proxy(Proxy.Type.HTTP, InetSocketAddress.createUnresolved(host, port))
        } else Proxy.NO_PROXY
    }

    fun route(url: String): String? {
        val proxy = select(URI(url))
        val address = proxy.address() as? InetSocketAddress ?: return null
        val scheme = if (proxy.type() == Proxy.Type.SOCKS) "socks5" else "http"
        return URI(scheme, null, address.hostString, address.port, null, null, null).toASCIIString()
    }

    fun selector(): ProxySelector = object : ProxySelector() {
        override fun select(uri: URI): List<Proxy> = listOf(this@ProxyResolver.select(uri))
        override fun connectFailed(uri: URI, sa: SocketAddress, ioe: java.io.IOException) = Unit
    }
}
