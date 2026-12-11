package cn.shiying.workshop.torrent

import cn.shiying.workshop.engine.ProxySettings
import okhttp3.Credentials
import okhttp3.Dns
import okhttp3.OkHttpClient
import okhttp3.Request
import java.io.ByteArrayOutputStream
import java.io.InputStream
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Proxy
import java.net.Socket
import java.net.URI
import java.net.URLEncoder
import java.nio.ByteBuffer
import java.nio.CharBuffer
import java.security.MessageDigest
import java.security.SecureRandom
import java.text.Normalizer
import java.util.Locale
import java.util.concurrent.Callable
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

const val MAX_TORRENT_BYTES = 8 * 1024 * 1024
private const val MAX_FILES = 10_000
private const val MAX_PIECES = 1_000_000
private const val MAX_TRACKERS = 64
private const val MAX_MAGNET = 8192
private const val PROBE_MILLIS = 2500
private const val TRACKER_URL = "https://raw.githubusercontent.com/ngosang/trackerslist/master/trackers_best.txt"

val PUBLIC_TRACKERS = listOf(
    "https://tracker.aburaya.live/announce",
    "https://track3r.site/announce",
    "https://t1.hloli.org/announce",
    "https://tracker.nekomi.cn/announce",
    "https://004430.xyz/announce",
    "https://tr.nyacat.pw/announce",
    "https://tracker.pmman.tech/announce",
    "https://ht.therarbg.to/announce",
    "https://tracker.7471.top/announce",
    "https://tracker.foreverpirates.co/announce",
    "https://open.ftorrent.com/announce",
    "https://tracker.gcrenwp.top/announce",
    "https://t.213891.xyz/announce",
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://open.demonii.com:1337/announce",
    "udp://open.tracker.cl:1337/announce",
    "udp://exodus.desync.com:6969/announce",
    "udp://tracker-udp.gbitt.info:80/announce",
    "udp://tracker.startwork.cv:1337/announce",
    "http://tracker.opentrackr.org:1337/announce",
)

const val DHT_BOOTSTRAP_NODES = "router.bittorrent.com:6881,router.utorrent.com:6881,dht.transmissionbt.com:6881,dht.aelitis.com:6881,dht.libtorrent.org:25401"

private val NON_PUBLIC_SUFFIXES = setOf("local", "localhost", "localdomain", "internal", "home",
    "lan", "test", "invalid", "onion", "i2p", "arpa", "example")
private val HOST_LABEL = Regex("[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
private val ENCODED_CONTROL = Regex("%(?:0[0-9a-f]|1[0-9a-f]|7f)", RegexOption.IGNORE_CASE)
private val RESERVED_PATH = Regex("(?i)(?:con|prn|aux|nul|clock\\$|com[1-9¹²³]|lpt[1-9¹²³])")

private fun Char.unsafeControl() = isISOControl() || Character.getType(this) == Character.FORMAT.toInt()
private fun ByteArray.strictText(): String = Charsets.UTF_8.newDecoder().decode(ByteBuffer.wrap(this)).toString()
private fun encodeText(text: String): ByteArray {
    val buffer = Charsets.UTF_8.newEncoder().encode(CharBuffer.wrap(text))
    return ByteArray(buffer.remaining()).also { buffer.get(it) }
}
internal fun ByteArray.hex(): String = joinToString("") { (it.toInt() and 255).toString(16).padStart(2, '0') }

internal fun isPublicAddress(address: InetAddress, allowFakeIp: Boolean = false): Boolean {
    val bytes = address.address.map { it.toInt() and 255 }
    if (bytes.size == 4) {
        val (a, b, c) = bytes
        if (allowFakeIp && a == 198 && b in 18..19) return true
        return a in 1..223 && a !in setOf(10, 127) &&
            !(a == 100 && b in 64..127 || a == 169 && b == 254 ||
                a == 172 && b in 16..31 || a == 192 && (b == 168 || b == 0 && c in setOf(0, 2) ||
                b == 88 && c == 99) || a == 198 && (b in 18..19 || b == 51 && c == 100) ||
                a == 203 && b == 0 && c == 113)
    }
    return bytes[0] in 0x20..0x3f && !(bytes[0] == 0x20 &&
        (bytes[1] == 2 || bytes[1] == 1 && (bytes[2] < 2 || bytes[2] == 0x0d && bytes[3] == 0xb8)))
}

private fun publicHost(value: String): Boolean {
    val host = value.removePrefix("[").removeSuffix("]").removeSuffix(".").lowercase(Locale.ROOT)
    if (host.isEmpty() || '%' in host) return false
    if (':' in host || host.all { it.isDigit() || it == '.' }) {
        if (':' !in host && !host.matches(Regex("(?:0|[1-9][0-9]{0,2})(?:\\.(?:0|[1-9][0-9]{0,2})){3}"))) return false
        return runCatching { isPublicAddress(InetAddress.getByName(host)) }.getOrDefault(false)
    }
    val labels = host.split('.')
    return host.length <= 253 && labels.size >= 2 && labels.last().any { it in 'a'..'z' } &&
        labels.last() !in NON_PUBLIC_SUFFIXES && labels.all(HOST_LABEL::matches)
}

fun filterTrackers(values: Iterable<String>, udp: Boolean = true): List<String> {
    val result = linkedSetOf<String>()
    for (value in values) {
        if (value.length !in 1..2048 || value.any { it.unsafeControl() || it.isWhitespace() || it in "\\#" } ||
            ENCODED_CONTROL.containsMatchIn(value)) continue
        val uri = runCatching { URI(value).parseServerAuthority() }.getOrNull() ?: continue
        val scheme = uri.scheme?.lowercase(Locale.ROOT)
        if (scheme != "http" && scheme != "https" && !(udp && scheme == "udp")) continue
        val host = uri.host?.lowercase(Locale.ROOT)?.removeSuffix(".") ?: continue
        val port = uri.port
        if (!publicHost(host) || uri.rawUserInfo != null || uri.rawAuthority.endsWith(':') ||
            port != -1 && port !in 1..65535 || scheme == "udp" && port == -1) continue
        val authority = if (port == -1 || scheme == "http" && port == 80 || scheme == "https" && port == 443)
            host else "$host:$port"
        val path = uri.rawPath.ifEmpty { "/" }
        val query = uri.rawQuery?.let { "?$it" }.orEmpty()
        result += URI("$scheme://$authority$path$query").toASCIIString()
        if (result.size == MAX_TRACKERS) break
    }
    return result.toList()
}

private fun decodeQueryPart(input: String): String {
    val bytes = encodeText(input)
    val out = ByteArrayOutputStream(bytes.size)
    var index = 0
    while (index < bytes.size) {
        when (val b = bytes[index++].toInt() and 255) {
            '%'.code -> {
                require(index + 1 < bytes.size) { "磁力链接编码不完整。" }
                val high = bytes[index++].toInt().toChar().digitToIntOrNull(16)
                val low = bytes[index++].toInt().toChar().digitToIntOrNull(16)
                require(high != null && low != null) { "磁力链接编码无效。" }
                out.write(high * 16 + low)
            }
            '+'.code -> out.write(' '.code)
            else -> out.write(b)
        }
    }
    return out.toByteArray().strictText()
}

private fun base32Hash(value: String): String {
    var acc = 0
    var bits = 0
    val result = ByteArrayOutputStream(20)
    for (char in value.uppercase(Locale.ROOT)) {
        val digit = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567".indexOf(char)
        acc = (acc shl 5) or digit
        bits += 5
        if (bits >= 8) {
            bits -= 8
            result.write(acc shr bits)
            acc = acc and ((1 shl bits) - 1)
        }
    }
    return result.toByteArray().hex()
}

fun parseMagnet(uri: String): ParsedMagnet {
    require(uri.length <= MAX_MAGNET && encodeText(uri).size <= MAX_MAGNET &&
        uri.startsWith("magnet:?", ignoreCase = true) && '#' !in uri && uri.none { it.unsafeControl() }) {
        "磁力链接格式无效或超过 8192 字节。"
    }
    val params = uri.substring(8).split('&', limit = 1025)
    require(params.size <= 1024) { "磁力链接参数过多。" }
    val v1 = linkedSetOf<String>()
    val v2 = linkedSetOf<String>()
    val candidates = mutableListOf<String>()
    var title: String? = null
    for (param in params) {
        val key = decodeQueryPart(param.substringBefore('='))
        val value = decodeQueryPart(param.substringAfter('=', ""))
        require((key + value).none { it.unsafeControl() || it == '#' }) { "磁力链接含有非法字符。" }
        if (key == "tr") candidates += value
        if (key == "dn" && title == null) title = value.trim().take(160).ifBlank { null }
        if (key != "xt") continue
        val hash = value.lowercase(Locale.ROOT)
        when {
            hash.matches(Regex("urn:btih:[0-9a-f]{40}")) -> v1 += hash.substring(9)
            hash.matches(Regex("urn:btih:[a-z2-7]{32}")) -> v1 += base32Hash(hash.substring(9))
            hash.matches(Regex("urn:btmh:1220[0-9a-f]{64}")) -> v2 += hash.substring(13)
        }
    }
    require(v1.size <= 1 && v2.size <= 1 && (v1.isNotEmpty() || v2.isNotEmpty())) {
        "磁力链接缺少有效识别码，或包含相互冲突的识别码。"
    }
    val h1 = v1.firstOrNull()
    val h2 = v2.firstOrNull()
    val xt = listOfNotNull(h1?.let { "xt=urn:btih:$it" }, h2?.let { "xt=urn:btmh:1220$it" })
    val canonical = StringBuilder("magnet:?").append(xt.joinToString("&"))
    val trackers = filterTrackers(candidates).filter {
        val entry = "&tr=" + URLEncoder.encode(it, "UTF-8")
        (canonical.length + entry.length <= MAX_MAGNET).also { fits -> if (fits) canonical.append(entry) }
    }
    return ParsedMagnet(canonical.toString(), title ?: (h1 ?: checkNotNull(h2)), h1, h2, trackers)
}

internal class Bencode(private val raw: ByteArray) {
    private var cursor = 0
    private var items = 0
    private val topFields = mutableMapOf<String, IntRange>()

    init { require(raw.size in 1..MAX_TORRENT_BYTES) { "种子大小超出 8 MiB 限制。" } }

    fun read(): Any = value(0).also { require(cursor == raw.size) { "种子末尾包含多余数据。" } }
    fun field(name: String): ByteArray? = topFields[name]?.let(raw::sliceArray)

    private fun value(depth: Int): Any {
        require(depth <= 32 && ++items <= 200_000 && cursor < raw.size) { "种子结构超过限制或数据不完整。" }
        return when (raw[cursor].toInt().toChar()) {
            'd' -> {
                cursor++
                val dict = linkedMapOf<String, Any>()
                while (!ended()) {
                    val key = (value(depth + 1) as? ByteArray)?.toString(Charsets.ISO_8859_1)
                        ?: throw IllegalArgumentException("种子字典键无效。")
                    require(key !in dict) { "种子含有重复字段。" }
                    val start = cursor
                    dict[key] = value(depth + 1)
                    if (depth == 0) topFields[key] = start until cursor
                }
                cursor++
                dict
            }
            'l' -> {
                cursor++
                val list = mutableListOf<Any>()
                while (!ended()) list += value(depth + 1)
                cursor++
                list
            }
            'i' -> {
                cursor++
                number('e', 20, signed = true)
            }
            else -> {
                val length = number(':', 8, signed = false)
                require(length <= raw.size - cursor) { "种子字节串不完整。" }
                raw.copyOfRange(cursor, cursor + length.toInt()).also { cursor += length.toInt() }
            }
        }
    }

    private fun ended(): Boolean {
        require(cursor < raw.size) { "种子结构不完整。" }
        return raw[cursor] == 'e'.code.toByte()
    }

    private fun number(end: Char, max: Int, signed: Boolean): Long {
        val start = cursor
        while (cursor < raw.size && cursor - start <= max && raw[cursor] != end.code.toByte()) cursor++
        require(cursor < raw.size && cursor - start in 1..max) { "种子数字格式无效。" }
        val token = String(raw, start, cursor - start, Charsets.US_ASCII)
        cursor++
        val digits = if (signed) token.removePrefix("-") else token
        require(digits.isNotEmpty() && digits.all { it in '0'..'9' } &&
            (digits.first() != '0' || token == "0")) { "种子数字格式无效。" }
        return token.toLongOrNull() ?: throw IllegalArgumentException("种子数字超出范围。")
    }
}

@Suppress("UNCHECKED_CAST")
private fun Any?.dictionary(): Map<String, Any> =
    this as? Map<String, Any> ?: throw IllegalArgumentException("种子字典字段无效。")
private fun Any?.text(): String = (this as? ByteArray)?.strictText()
    ?: throw IllegalArgumentException("种子文本字段无效。")

internal fun pathKey(segment: String): String {
    require(segment.isNotBlank() && segment !in setOf(".", "..") && segment.length <= 255 &&
        encodeText(segment).size <= 255 && !segment.endsWith('.') && !segment.endsWith(' ') &&
        segment.none { it.unsafeControl() || it in "<>:\"/\\|?*" } &&
        !RESERVED_PATH.matches(segment.substringBefore('.').trimEnd())) { "种子包含不安全的文件或目录名称。" }
    return Normalizer.normalize(Normalizer.normalize(segment, Normalizer.Form.NFC)
        .uppercase(Locale.ROOT).lowercase(Locale.ROOT), Normalizer.Form.NFC)
}

internal fun validateTorrentFiles(files: List<TorrentFileEntry>): List<TorrentFileEntry> {
    require(files.size in 1..MAX_FILES) { "种子文件数超出限制。" }
    val leaves = hashSetOf<String>()
    val directories = hashMapOf<String, String>()
    var total = 0L
    return files.map { file ->
        val path = file.relPath
        val parts = path.split('/')
        require(path.length <= 4096 && parts.size <= 33 &&
            file.sizeBytes in 0..(Long.MAX_VALUE - total)) { "种子路径或文件长度超出限制。" }
        total += file.sizeBytes
        val keys = parts.map(::pathKey)
        val key = keys.joinToString("/")
        require(key !in directories && leaves.add(key)) { "种子包含重名或文件与目录冲突。" }
        for (count in 1 until keys.size) {
            val parent = keys.take(count).joinToString("/")
            val spelling = parts.take(count).joinToString("/")
            val prior = directories.putIfAbsent(parent, spelling)
            require(parent !in leaves && (prior == null || prior == spelling)) { "种子包含重名或文件与目录冲突。" }
        }
        file.copy(normKey = key)
    }
}

private fun fileAttributes(entry: Map<String, Any>): Pair<Long, Boolean> {
    val attr = entry["attr"]?.text().orEmpty()
    require('l' !in attr && "symlink path" !in entry) { "种子不能含有符号链接。" }
    val length = entry["length"] as? Long
    require(length != null && length >= 0) { "种子文件长度无效。" }
    return length to ('p' in attr)
}

private fun fileEntry(index: Int, path: String, attrs: Pair<Long, Boolean>) =
    TorrentFileEntry(index, path, "", attrs.first, attrs.second)

private fun v1Files(info: Map<String, Any>, title: String, legacyTitle: String): List<TorrentFileEntry> {
    if ("files" !in info) return validateTorrentFiles(listOf(fileEntry(0, title, fileAttributes(info))))
    val entries = info["files"] as? List<*>
    require("length" !in info && entries != null && entries.size in 1..MAX_FILES) { "多文件种子清单无效。" }
    val fallback = mutableListOf<TorrentFileEntry>()
    val preferred = entries.mapIndexed { index, value ->
        val entry = value.dictionary()
        val attrs = fileAttributes(entry)
        fun path(field: String): String {
            val parts = entry[field] as? List<*>
            require(parts != null && parts.size in 1..32) { "种子文件路径无效。" }
            return parts.map { it.text().also(::pathKey) }.joinToString("/")
        }
        val legacy = path("path")
        fallback += fileEntry(index, "$legacyTitle/$legacy", attrs)
        fileEntry(index, "$title/" + if ("path.utf-8" in entry) path("path.utf-8") else legacy, attrs)
    }
    validateTorrentFiles(fallback)
    return validateTorrentFiles(preferred)
}

private fun ceilingPieces(bytes: Long, piece: Int): Long = bytes / piece + if (bytes % piece != 0L) 1 else 0

private fun v2Files(tree: Map<String, Any>, title: String, piece: Int, hybridMulti: Boolean):
    Pair<List<TorrentFileEntry>, Boolean> {
    val files = mutableListOf<TorrentFileEntry>()
    var pieces = 0L
    fun visit(node: Map<String, Any>, parts: List<String>) {
        require(node.isNotEmpty() && parts.size <= 32) { "种子文件树无效。" }
        if ("" in node) {
            require(node.size == 1 && parts.isNotEmpty() && files.size < MAX_FILES) { "种子文件树超限或存在冲突。" }
            val entry = node[""].dictionary()
            val attrs = fileAttributes(entry)
            val root = entry["pieces root"] as? ByteArray
            require(attrs.first == 0L && "pieces root" !in entry || root?.size == 32) { "种子文件分片树根无效。" }
            val count = ceilingPieces(attrs.first, piece)
            require(count <= MAX_PIECES - pieces) { "种子分片数超出限制。" }
            pieces += count
            files += fileEntry(files.size, parts.joinToString("/"), attrs)
        } else {
            for ((key, child) in node) {
                val part = key.toByteArray(Charsets.ISO_8859_1).strictText().also(::pathKey)
                visit(child.dictionary(), parts + part)
            }
        }
    }
    visit(tree, emptyList())
    val single = !hybridMulti && files.size == 1 && '/' !in files.single().relPath
    return validateTorrentFiles(if (single) files else files.map { it.copy(relPath = "$title/${it.relPath}") }) to !single
}

fun parseTorrentBytes(raw: ByteArray): ParsedTorrent {
    val reader = Bencode(raw)
    val top = reader.read().dictionary()
    val info = top["info"].dictionary()
    val infoBytes = checkNotNull(reader.field("info"))
    val legacyTitle = info["name"].text().also(::pathKey)
    val title = (info["name.utf-8"] ?: info["name"]).text().also(::pathKey)
    val pieceLong = info["piece length"] as? Long
    require(pieceLong != null && pieceLong in 1..Int.MAX_VALUE.toLong()) { "分片长度无效。" }
    val piece = pieceLong.toInt()
    val v2 = info["meta version"] == 2L
    require("meta version" !in info || v2) { "不支持此种子版本。" }
    val v1 = !v2 || "pieces" in info
    var files: List<TorrentFileEntry>? = null
    var multi = "files" in info
    require("private" !in info || info["private"] in listOf(0L, 1L)) { "种子隐私标记无效。" }
    require("symlink path" !in info && 'l' !in info["attr"]?.text().orEmpty()) { "种子不能含有符号链接。" }
    if (v1) {
        val hashes = info["pieces"] as? ByteArray
        require(hashes != null && hashes.size % 20 == 0 && hashes.size / 20 <= MAX_PIECES) { "种子分片清单无效。" }
        files = v1Files(info, title, legacyTitle)
        require(ceilingPieces(files.sumOf { it.sizeBytes }, piece) == hashes.size.toLong() / 20) {
            "种子分片数与文件长度不一致。"
        }
    }
    if (v2) {
        require(piece >= 16_384 && piece and (piece - 1) == 0) { "种子分片长度无效。" }
        val (tree, treeMulti) = v2Files(info["file tree"].dictionary(), title, piece, multi)
        val v1Files = files
        fun comparable(entries: List<TorrentFileEntry>) = entries.filterNot { it.isPad }.map { it.relPath to it.sizeBytes }.toSet()
        require(v1Files == null || comparable(v1Files) == comparable(tree)) { "混合种子的两份文件清单不一致。" }
        files = v1Files ?: tree
        multi = treeMulti
    }
    val candidates = buildList {
        add(top["announce"])
        (top["announce-list"] as? List<*>)?.forEach { if (it is List<*>) addAll(it) }
    }.mapNotNull { (it as? ByteArray)?.let { bytes -> runCatching { bytes.strictText() }.getOrNull() } }
    val safe = ByteArrayOutputStream().apply {
        write("d4:info".toByteArray())
        write(infoBytes)
        if (v2 && "piece layers" in top) {
            val layers = top["piece layers"].dictionary()
            require(layers.all { (key, value) -> key.length == 32 && value is ByteArray &&
                value.size % 32 == 0 && value.size / 32 <= MAX_PIECES }) { "种子分片层损坏。" }
            write("12:piece layers".toByteArray())
            write(checkNotNull(reader.field("piece layers")))
        }
        write('e'.code)
    }.toByteArray()
    val manifest = checkNotNull(files)
    require(manifest.any { !it.isPad }) { "种子没有可下载的文件。" }
    return ParsedTorrent(
        if (v1) MessageDigest.getInstance("SHA-1").digest(infoBytes).hex() else null,
        if (v2) MessageDigest.getInstance("SHA-256").digest(infoBytes).hex() else null,
        title, info["private"] == 1L, multi, piece, manifest, filterTrackers(candidates), safe,
    )
}

fun TorrentPreferences.validated(): TorrentPreferences {
    require(seedMode in setOf("stop", "moderate", "forever") && shareRatio in 0.1..100.0 &&
        seedMinutes in 1..43_200 && uploadLimitKbps in 0..1_000_000 && downloadLimitKbps in 0..1_000_000) {
        "磁力下载设置超出有效范围。"
    }
    return copy(trackers = filterTrackers(trackers))
}

fun wifiPaused(prefs: TorrentPreferences, network: TorrentNetwork): Boolean =
    prefs.wifiOnly && network != TorrentNetwork.WIFI

internal fun TorrentNetworkPolicy.trackersForTask(originals: List<String>, isPrivate: Boolean): List<String> =
    (originals + if (isPrivate) emptyList() else extraTrackers).distinct()

fun shareStopState(policy: TorrentTaskPolicy, selectedBytes: Long, uploadedBytes: Long, seedingSeconds: Double): String? =
    when {
        policy.seedMode == "stop" -> "stopped_manual"
        policy.seedMode != "moderate" -> null
        selectedBytes > 0 && uploadedBytes.toDouble() / selectedBytes >= policy.shareRatio -> "stopped_ratio"
        seedingSeconds >= policy.seedMinutes * 60.0 -> "stopped_time"
        else -> null
    }

data class TorrentSystemProxy(val host: String? = null, val port: Int = 0, val pac: Boolean = false)
data class TorrentProxy(val scheme: String, val host: String, val port: Int, val username: String = "", val password: String = "") {
    override fun toString() = "TorrentProxy"
}

fun resolveNetworkPolicy(prefs: TorrentPreferences, manual: ProxySettings? = null,
    system: TorrentSystemProxy = TorrentSystemProxy(), allowFakeIp: Boolean = false): TorrentNetworkPolicy {
    val proxy = when {
        !prefs.useProxy -> null
        manual != null -> {
            val address = manual.endpoint()
            TorrentProxy(address.scheme, address.host.removePrefix("[").removeSuffix("]"), address.port,
                manual.username, manual.password)
        }
        system.pac -> throw IllegalArgumentException("系统正在使用自动代理脚本，请关闭磁力代理或改用手动静态代理。")
        !system.host.isNullOrBlank() && system.port in 1..65535 -> TorrentProxy("http", system.host, system.port)
        else -> null
    }
    return TorrentNetworkPolicy(proxy, filterTrackers(prefs.trackers.ifEmpty { PUBLIC_TRACKERS }, udp = proxy == null),
        allowFakeIp = allowFakeIp)
}

internal fun InputStream.readBounded(limit: Int): ByteArray {
    val output = ByteArrayOutputStream()
    val buffer = ByteArray(16 * 1024)
    while (true) {
        val count = read(buffer)
        if (count == -1) return output.toByteArray()
        require(count <= limit - output.size()) { "读取内容超出大小限制。" }
        output.write(buffer, 0, count)
    }
}

private fun dnsPublic(host: String, allowFakeIp: Boolean): List<InetAddress> = InetAddress.getAllByName(host).toList().also {
    require(it.isNotEmpty() && it.all { address -> isPublicAddress(address, allowFakeIp) }) { "节点地址不可用。" }
}

// The target name is sent inside the proxy connection so the device never looks it up locally.
private class SocksTunnel(private val proxy: TorrentProxy, private val host: String) : Socket(Proxy.NO_PROXY) {
    override fun connect(endpoint: java.net.SocketAddress, timeout: Int) {
        val port = (endpoint as InetSocketAddress).port
        super.connect(InetSocketAddress(proxy.host, proxy.port), timeout)
        val priorTimeout = soTimeout
        soTimeout = if (timeout > 0) timeout else PROBE_MILLIS
        try {
            val output = getOutputStream()
            val input = getInputStream()
            val user = encodeText(proxy.username)
            val password = encodeText(proxy.password)
            val method = if (user.isEmpty()) 0 else 2
            output.write(byteArrayOf(5, 1, method.toByte()))
            require(input.read() == 5 && input.read() == method)
            if (method == 2) {
                require(user.size in 1..255 && password.size <= 255)
                output.write(byteArrayOf(1, user.size.toByte()) + user + byteArrayOf(password.size.toByte()) + password)
                require(input.read() == 1 && input.read() == 0)
            }
            val name = host.toByteArray(Charsets.US_ASCII)
            require(name.size in 1..255)
            output.write(byteArrayOf(5, 1, 0, 3, name.size.toByte()) + name +
                byteArrayOf((port shr 8).toByte(), port.toByte()))
            require(input.read() == 5 && input.read() == 0 && input.read() == 0)
            val length = when (input.read()) {
                1 -> 4
                3 -> input.read()
                4 -> 16
                else -> -1
            }
            require(length >= 0)
            repeat(length + 2) { require(input.read() >= 0) }
        } catch (error: Exception) {
            close()
            throw java.io.IOException("代理连接未建立。", error)
        } finally {
            if (!isClosed) soTimeout = priorTimeout
        }
    }
}

private fun webClient(policy: TorrentNetworkPolicy, targetHost: String, timeout: Int): OkHttpClient {
    val proxy = policy.proxy
    val builder = OkHttpClient.Builder()
        .callTimeout(timeout.toLong(), TimeUnit.MILLISECONDS)
        .connectTimeout(timeout.toLong(), TimeUnit.MILLISECONDS)
        .readTimeout(timeout.toLong(), TimeUnit.MILLISECONDS)
        .followRedirects(false).followSslRedirects(false).retryOnConnectionFailure(false)
    when {
        proxy == null -> builder.proxy(Proxy.NO_PROXY).dns(object : Dns {
            override fun lookup(hostname: String): List<InetAddress> = dnsPublic(hostname, policy.allowFakeIp)
        })
        proxy.scheme == "http" -> builder.proxy(Proxy(Proxy.Type.HTTP, InetSocketAddress(proxy.host, proxy.port)))
            .proxyAuthenticator { _, response ->
                if (proxy.username.isEmpty() || response.request.header("Proxy-Authorization") != null) null
                else response.request.newBuilder().header("Proxy-Authorization",
                    Credentials.basic(proxy.username, proxy.password, Charsets.UTF_8)).build()
            }
        else -> builder.proxy(Proxy.NO_PROXY)
            .dns(object : Dns {
                override fun lookup(hostname: String): List<InetAddress> =
                    listOf(InetAddress.getByAddress(byteArrayOf(0, 0, 0, 0)))
            })
            .socketFactory(object : javax.net.SocketFactory() {
                override fun createSocket(): Socket = SocksTunnel(proxy, targetHost)
                override fun createSocket(host: String, port: Int): Socket = unsupported()
                override fun createSocket(host: InetAddress, port: Int): Socket = unsupported()
                override fun createSocket(host: String, port: Int, local: InetAddress, localPort: Int): Socket = unsupported()
                override fun createSocket(host: InetAddress, port: Int, local: InetAddress, localPort: Int): Socket = unsupported()
                private fun unsupported(): Nothing = throw UnsupportedOperationException()
            })
    }
    return builder.build()
}

fun refreshPublicTrackers(policy: TorrentNetworkPolicy): List<String> {
    val client = webClient(policy, URI(TRACKER_URL).host, 15_000)
    val request = Request.Builder().url(TRACKER_URL).build()
    val result = client.newCall(request).execute().use { response ->
        require(response.isSuccessful) { "公开节点列表暂时无法读取。" }
        val body = checkNotNull(response.body)
        require(body.contentLength() <= 512 * 1024) { "公开节点列表超过大小限制。" }
        filterTrackers(body.byteStream().readBounded(512 * 1024).strictText().lineSequence().map(String::trim).toList())
    }
    require(result.isNotEmpty()) { "更新列表里没有可用的公开节点。" }
    return result
}

interface TorrentNetworkProbes {
    fun proxy(proxy: TorrentProxy): Boolean
    fun tracker(url: String, policy: TorrentNetworkPolicy): Boolean
    fun bootstrap(entry: String, allowFakeIp: Boolean): Boolean
}

private object ReadOnlyProbes : TorrentNetworkProbes {
    private val random = SecureRandom()

    override fun proxy(proxy: TorrentProxy): Boolean = Socket(Proxy.NO_PROXY).use { socket ->
        socket.connect(InetSocketAddress(proxy.host, proxy.port), PROBE_MILLIS)
        true
    }

    override fun tracker(url: String, policy: TorrentNetworkPolicy): Boolean {
        val client = webClient(policy, URI(url).host, PROBE_MILLIS)
        val request = Request.Builder().url(url).head().build()
        return client.newCall(request).execute().use { it.code in 200..499 && it.code != 407 }
    }

    override fun bootstrap(entry: String, allowFakeIp: Boolean): Boolean {
        val transaction = ByteArray(4).also(random::nextBytes)
        val packet = "d1:ad2:id20:".toByteArray() + ByteArray(20).also(random::nextBytes) +
            "e1:q4:ping1:t4:".toByteArray() + transaction + "1:y1:qe".toByteArray()
        val port = entry.substringAfterLast(':').toInt()
        val host = dnsPublic(entry.substringBeforeLast(':'), allowFakeIp).first()
        return DatagramSocket().use { socket ->
            socket.connect(host, port)
            socket.soTimeout = PROBE_MILLIS
            socket.send(DatagramPacket(packet, packet.size))
            val reply = DatagramPacket(ByteArray(2048), 2048)
            socket.receive(reply)
            val fields = Bencode(reply.data.copyOf(reply.length)).read().dictionary()
            (fields["t"] as? ByteArray)?.contentEquals(transaction) == true &&
                fields["y"]?.text() == "r" && (fields["r"].dictionary()["id"] as? ByteArray)?.size == 20
        }
    }
}

private val diagnosticPool = Executors.newFixedThreadPool(24) { runnable ->
    Thread(runnable, "torrent-network-check").apply { isDaemon = true }
}

fun diagnoseTorrentNetwork(prefs: TorrentPreferences, network: TorrentNetwork,
    networkPolicy: Result<TorrentNetworkPolicy>, probes: TorrentNetworkProbes = ReadOnlyProbes,
    vpnActive: Boolean = false): TorrentDiagnosisReport {
    val route = networkPolicy.getOrNull()
    val proxy = route?.proxy
    // Use the public defaults so an imported task's private tracker is never sent a diagnostic request.
    val web = filterTrackers(PUBLIC_TRACKERS, udp = false)
    val bootstrap = DHT_BOOTSTRAP_NODES.split(',')
    val blocked = wifiPaused(prefs, network)
    val canProbe = route != null && network != TorrentNetwork.OFFLINE && !blocked
    val work = buildList<Callable<Boolean>> {
        if (canProbe && proxy != null) add(Callable { probes.proxy(proxy) })
        if (canProbe) web.forEach { url -> add(Callable { probes.tracker(url, checkNotNull(route)) }) }
        if (canProbe && proxy == null) {
            val allowFakeIp = checkNotNull(route).allowFakeIp
            bootstrap.forEach { entry -> add(Callable { probes.bootstrap(entry, allowFakeIp) }) }
        }
    }
    val results = diagnosticPool.invokeAll(work, 2800, TimeUnit.MILLISECONDS)
        .map { runCatching { it.get() }.getOrDefault(false) }
    val checkedProxy = canProbe && proxy != null
    val proxyOk = checkedProxy && results.firstOrNull() == true
    val webCount = results.drop(if (checkedProxy) 1 else 0).take(web.size).count { it }
    val autoCount = if (proxy == null) results.drop(web.size).count { it } else 0
    val modeItem = when {
        route == null -> TorrentDiagnosisItem("联网模式", "代理设置无法使用，请关闭磁力代理或改用手动静态代理。", "error")
        proxy == null -> TorrentDiagnosisItem("联网模式",
            if (vpnActive) "正在使用系统代理通道。" else "正在使用直连。", "ok")
        proxyOk -> TorrentDiagnosisItem("联网模式", "代理端口可以连接。", "ok")
        !checkedProxy -> TorrentDiagnosisItem("联网模式", "已设置代理，当前网络条件下未测试端口。", "warn")
        else -> TorrentDiagnosisItem("联网模式", "代理端口连不上，请检查代理是否已启动。", "error")
    }
    val description = buildString {
        append(when (network) {
            TorrentNetwork.WIFI -> "已连接无线网络"
            TorrentNetwork.MOBILE -> "正在使用移动网络"
            TorrentNetwork.OTHER -> "已连接其他网络"
            TorrentNetwork.OFFLINE -> "当前没有网络"
        })
        if (vpnActive) append("（已开启系统代理通道）")
        append("。")
        if (blocked) append("仅限无线网络已开启，磁力任务会暂停。")
    }
    val networkItem = TorrentDiagnosisItem("当前网络", description, when {
        network == TorrentNetwork.OFFLINE -> "error"
        blocked -> "warn"
        else -> "ok"
    })
    val nodes = TorrentDiagnosisItem("公开加速节点",
        if (canProbe) "$webCount / ${web.size} 个节点有回应。" else "当前条件下未探测节点。",
        if (webCount > 0) "ok" else "warn")
    val discovery = when {
        proxy != null -> TorrentDiagnosisItem("全网自动寻源", "使用代理时已自动关闭，避免绕过代理。", "info")
        !canProbe -> TorrentDiagnosisItem("全网自动寻源", "当前条件下未探测入口。", "warn")
        else -> TorrentDiagnosisItem("全网自动寻源", "$autoCount / ${bootstrap.size} 个入口有回应。",
            if (autoCount > 0) "ok" else "warn")
    }
    val items = listOf(modeItem, networkItem, nodes, discovery)
    val level = if (items.any { it.level == "error" }) "error" else if (items.any { it.level == "warn" }) "warn" else "ok"
    val summary = when {
        route == null -> "请先修正代理设置，再重新体检。"
        network == TorrentNetwork.OFFLINE -> "请先连接网络，再重新体检。"
        blocked -> "连上无线网络后，磁力任务会继续。"
        checkedProxy && !proxyOk -> "请检查代理是否已启动，以及地址和端口是否填写正确。"
        webCount == 0 && autoCount == 0 -> "这次没有探到可用入口，可以换个网络再试。"
        level == "warn" -> "部分入口暂时没有回应，有其他入口可用时仍可尝试下载。"
        else -> "当前网络可用于查找下载来源，速度还取决于分享者。"
    }
    return TorrentDiagnosisReport(items, summary, level)
}
