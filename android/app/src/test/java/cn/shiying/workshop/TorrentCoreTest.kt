package cn.shiying.workshop

import cn.shiying.workshop.engine.ProxySettings
import cn.shiying.workshop.torrent.DHT_BOOTSTRAP_NODES
import cn.shiying.workshop.torrent.MAX_TORRENT_BYTES
import cn.shiying.workshop.torrent.PUBLIC_TRACKERS
import cn.shiying.workshop.torrent.TorrentNetwork
import cn.shiying.workshop.torrent.TorrentNetworkPolicy
import cn.shiying.workshop.torrent.TorrentNetworkProbes
import cn.shiying.workshop.torrent.TorrentPreferences
import cn.shiying.workshop.torrent.TorrentProxy
import cn.shiying.workshop.torrent.TorrentSystemProxy
import cn.shiying.workshop.torrent.TorrentTaskPolicy
import cn.shiying.workshop.torrent.diagnoseTorrentNetwork
import cn.shiying.workshop.torrent.filterTrackers
import cn.shiying.workshop.torrent.hex
import cn.shiying.workshop.torrent.isPublicAddress
import cn.shiying.workshop.torrent.parseMagnet
import cn.shiying.workshop.torrent.parseTorrentBytes
import cn.shiying.workshop.torrent.resolveNetworkPolicy
import cn.shiying.workshop.torrent.shareStopState
import cn.shiying.workshop.torrent.wifiPaused
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.ByteArrayOutputStream
import java.io.OutputStream
import java.net.InetAddress
import java.security.MessageDigest
import java.util.concurrent.atomic.AtomicInteger

class TorrentCoreTest {
    private val v1 = "0123456789abcdef".repeat(2) + "01234567"
    private val v2 = "0123456789abcdef".repeat(4)
    private val magnet = "magnet:?xt=urn:btih:$v1"

    @Test
    fun magnetNormalizesHexBase32AndHybrid() {
        val hex = parseMagnet("magnet:?xt=urn:btih:${v1.uppercase()}&dn=示例")
        assertEquals(v1, hex.infohashV1)
        assertEquals("示例", hex.title)
        assertEquals(magnet, hex.uri)
        val base32 = parseMagnet("magnet:?xt=URN%3ABTIH%3A" + "7".repeat(32))
        assertEquals("ff".repeat(20), base32.infohashV1)
        val onlyV2 = parseMagnet("magnet:?xt=urn:btmh:1220$v2")
        assertEquals(v2, onlyV2.infohashV2)
        assertNull(onlyV2.infohashV1)
        val hybrid = parseMagnet("$magnet&xt=urn:btmh:1220$v2")
        assertEquals(v1, hybrid.infohashV1)
        assertEquals(v2, hybrid.infohashV2)
    }

    @Test
    fun magnetStripsUnsafeParametersAndDeduplicatesPublicTrackers() {
        val parsed = parseMagnet(magnet + "&dn=示例&ws=https%3A%2F%2Fexample.com%2Ffile" +
            "&as=https%3A%2F%2Fexample.com&xs=https%3A%2F%2Fexample.com&x.pe=127.0.0.1%3A6881" +
            "&tr=http%3A%2F%2F127.0.0.1%2Fannounce" + "&tr=https%3A%2F%2Ftrack3r.site%2Fannounce".repeat(2))
        assertEquals(listOf("https://track3r.site/announce"), parsed.trackers)
        assertEquals("$magnet&tr=https%3A%2F%2Ftrack3r.site%2Fannounce", parsed.uri)
    }

    @Test
    fun magnetRejectsOversizeControlFragmentMalformedAndConflictingValues() {
        for (text in listOf(
            "$magnet&dn=" + "中".repeat(3000), "$magnet&dn=hi\n", "$magnet&unused=%00",
            "$magnet#piece", "$magnet&dn=%Q0", "$magnet&xt=urn:btih:" + "ff".repeat(20),
            "magnet:?xt=urn:btmh:1111$v2",
        )) assertThrows(IllegalArgumentException::class.java) { parseMagnet(text) }
    }

    @Test
    fun v1SingleFilePreservesOriginalHashAndStripsExternalFields() {
        val info = fileInfo() + ("private" to 1)
        val raw = torrent(info, mapOf(
            "announce" to "https://track3r.site/announce",
            "announce-list" to listOf(listOf("udp://tracker.opentrackr.org:1337/announce")),
            "url-list" to listOf("http://127.0.0.1/media"),
            "httpseeds" to listOf("https://example.com/content"),
            "nodes" to listOf(listOf("localhost", 6881)),
        ))
        val parsed = parseTorrentBytes(raw)
        assertEquals(hash("SHA-1", info), parsed.infohashV1)
        assertNull(parsed.infohashV2)
        assertTrue(parsed.isPrivate)
        assertFalse(parsed.isMultiFile)
        assertEquals(16_384, parsed.pieceLength)
        assertEquals(5L, parsed.files.single().sizeBytes)
        assertEquals("clip.bin", parsed.files.single().relPath)
        assertEquals(listOf("https://track3r.site/announce", "udp://tracker.opentrackr.org:1337/announce"), parsed.trackers)
        assertArrayEquals(torrent(info), parsed.safeTorrentBytes)
    }

    @Test
    fun v1MultiFilePreservesIndexesPreferredPathsAndPadding() {
        val files = listOf(
            file("old.bin") + ("path.utf-8" to listOf("短片.bin")),
            file(".pad", "3") + ("attr" to "p"),
            file("docs", "README.txt"),
        )
        val parsed = parseTorrentBytes(torrent(multiInfo(files)))
        assertTrue(parsed.isMultiFile)
        assertEquals(listOf(0, 1, 2), parsed.files.map { it.fileIndex })
        assertEquals(listOf("Bundle/短片.bin", "Bundle/.pad/3", "Bundle/docs/README.txt"), parsed.files.map { it.relPath })
        assertEquals(listOf(false, true, false), parsed.files.map { it.isPad })
        assertEquals("bundle/docs/readme.txt", parsed.files.last().normKey)
        assertFalse(parsed.files.any { it.selected })
    }

    @Test
    fun v2AndHybridKeepHashesAndPieceLayers() {
        val root = "r".repeat(32)
        val info = v2Info(16_385L, root)
        val layers = mapOf(root to ByteArray(64) { 2 })
        val safe = torrent(info, mapOf("piece layers" to layers))
        val parsed = parseTorrentBytes(torrent(info, mapOf("piece layers" to layers, "url-list" to "https://example.com")))
        assertEquals(hash("SHA-256", info), parsed.infohashV2)
        assertNull(parsed.infohashV1)
        assertEquals("clip.bin", parsed.files.single().relPath)
        assertArrayEquals(safe, parsed.safeTorrentBytes)

        val hybrid = info + mapOf("length" to 16_385L, "pieces" to ByteArray(40))
        val combined = parseTorrentBytes(torrent(hybrid))
        assertEquals(hash("SHA-1", hybrid), combined.infohashV1)
        assertEquals(hash("SHA-256", hybrid), combined.infohashV2)
        assertThrows(IllegalArgumentException::class.java) {
            parseTorrentBytes(torrent(hybrid + ("length" to 16_386L)))
        }
        assertThrows(IllegalArgumentException::class.java) {
            parseTorrentBytes(torrent(info, mapOf("piece layers" to mapOf(root to ByteArray(31)))))
        }
    }

    @Test
    fun torrentRejectsTraversalCaseNfcDirectoryConflictsAndSymlinks() {
        val invalid = listOf(
            listOf(file("..", "clip.bin")), listOf(file("")), listOf(file("a/b")), listOf(file("news\nclip")),
            listOf(file("COM1.txt")), listOf(file("Clip.bin"), file("clip.bin")), listOf(file("é"), file("e\u0301")),
            listOf(file("docs"), file("docs", "child")), listOf(file("docs", "child"), file("docs")),
            listOf(file("docs", "child"), file("DOCS", "another")),
            listOf(file("safe") + ("path.utf-8" to listOf("..", "unsafe"))),
            listOf(file("link") + mapOf("attr" to "l", "symlink path" to listOf("clip.bin"))),
        )
        for (files in invalid) assertThrows(IllegalArgumentException::class.java) {
            parseTorrentBytes(torrent(multiInfo(files)))
        }
    }

    @Test
    fun bencodeRejectsBombsMalformedFieldsAndInvalidPieceCounts() {
        for (value in listOf("d4:infoi1e4:infoi2ee", "i-0e", "03:abc", "4:abc", "0:0:",
            "l".repeat(33) + "0:" + "e".repeat(33), "l" + "0:".repeat(200_001) + "e")) {
            assertThrows(IllegalArgumentException::class.java) { parseTorrentBytes(value.toByteArray()) }
        }
        assertThrows(IllegalArgumentException::class.java) { parseTorrentBytes(ByteArray(MAX_TORRENT_BYTES + 1)) }
        assertThrows(IllegalArgumentException::class.java) {
            parseTorrentBytes(torrent(multiInfo(List(10_001) { file("file-$it") })))
        }
        assertThrows(IllegalArgumentException::class.java) {
            parseTorrentBytes(torrent(fileInfo() + ("pieces" to ByteArray(40))))
        }
        assertThrows(IllegalArgumentException::class.java) {
            parseTorrentBytes(torrent(v2Info(16_384L * 1_000_001, "r".repeat(32))))
        }
    }

    @Test
    fun all22TrackersPassAndPrivateAddressesAreRejected() {
        assertEquals(22, PUBLIC_TRACKERS.size)
        assertEquals(PUBLIC_TRACKERS, filterTrackers(PUBLIC_TRACKERS))
        assertEquals(13, PUBLIC_TRACKERS.count { it.startsWith("https:") })
        assertEquals(8, PUBLIC_TRACKERS.count { it.startsWith("udp:") })
        assertEquals(1, PUBLIC_TRACKERS.count { it.startsWith("http:") })
        assertEquals(5, DHT_BOOTSTRAP_NODES.split(',').size)
        assertEquals(listOf("https://tracker.example.com/announce", "http://[2606:4700::1111]/announce"),
            filterTrackers(listOf(
                "https://Tracker.Example.com:443/announce", "http://[2606:4700::1111]/announce",
                "https://admin:secret@tracker.example.com/announce", "http://127.0.0.1/announce",
                "http://100.64.0.1/announce", "http://169.254.169.254/announce", "http://[::1]/announce",
                "http://[::ffff:127.0.0.1]/announce", "http://10.1.2.3/announce", "http://127.1/announce",
                "http://0177.0.0.1/announce", "http://my-box.local/announce", "http://localhost/announce",
                "udp://tracker.example.com/announce", "http://tracker.example.com/%0a", "http://tracker.example.com:0",
            )))
    }

    @Test
    fun proxyDefaultsToDirectUsesStaticAndRejectsPac() {
        val defaults = TorrentPreferences()
        val manual = ProxySettings("socks5h://127.0.0.1:7890", "operator", "private-secret")
        assertFalse(resolveNetworkPolicy(defaults, manual, TorrentSystemProxy(pac = true)).usingProxy)
        assertEquals(PUBLIC_TRACKERS, resolveNetworkPolicy(defaults).extraTrackers)
        val enabled = defaults.copy(useProxy = true)
        assertFalse(resolveNetworkPolicy(enabled).usingProxy)
        val system = resolveNetworkPolicy(enabled, system = TorrentSystemProxy("127.0.0.1", 8080))
        assertEquals(TorrentProxy("http", "127.0.0.1", 8080), system.proxy)
        assertEquals(14, system.extraTrackers.size)
        assertTrue(system.extraTrackers.none { it.startsWith("udp:") })
        val authenticated = resolveNetworkPolicy(enabled, manual, TorrentSystemProxy(pac = true))
        assertEquals(TorrentProxy("socks5h", "127.0.0.1", 7890, "operator", "private-secret"), authenticated.proxy)
        assertFalse("private-secret" in authenticated.toString())
        val error = assertThrows(IllegalArgumentException::class.java) {
            resolveNetworkPolicy(enabled, system = TorrentSystemProxy(pac = true))
        }
        assertTrue(error.message.orEmpty().contains("自动代理脚本"))
        assertThrows(WorkshopException::class.java) { resolveNetworkPolicy(enabled, ProxySettings("file://localhost:80")) }
    }

    @Test
    fun wifiGuardAndAllSeedModesRespectThresholds() {
        val defaults = TorrentPreferences()
        assertTrue(defaults.wifiOnly)
        assertFalse(wifiPaused(defaults, TorrentNetwork.WIFI))
        assertTrue(wifiPaused(defaults, TorrentNetwork.MOBILE))
        assertTrue(wifiPaused(defaults, TorrentNetwork.OFFLINE))
        assertTrue(wifiPaused(defaults, TorrentNetwork.OTHER))
        assertFalse(wifiPaused(defaults.copy(wifiOnly = false), TorrentNetwork.MOBILE))
        val moderate = TorrentTaskPolicy("moderate", 1.0, 30)
        assertNull(shareStopState(moderate, 100, 99, 1799.9))
        assertEquals("stopped_ratio", shareStopState(moderate, 100, 100, 0.0))
        assertEquals("stopped_time", shareStopState(moderate, 100, 99, 1800.0))
        assertNull(shareStopState(moderate, 0, 0, 0.0))
        assertEquals("stopped_manual", shareStopState(moderate.copy(seedMode = "stop"), 100, 0, 0.0))
        assertNull(shareStopState(moderate.copy(seedMode = "forever"), 100, Long.MAX_VALUE, Double.MAX_VALUE))
    }

    @Test
    fun networkDiagnosisUsesFourPlainChineseItemsWithoutProxySecrets() {
        val probes = TestProbes()
        val prefs = TorrentPreferences()
        val expected = listOf("联网模式", "当前网络", "公开加速节点", "全网自动寻源")
        val direct = diagnoseTorrentNetwork(prefs, TorrentNetwork.WIFI, Result.success(resolveNetworkPolicy(prefs)), probes)
        assertEquals("ok", direct.level)
        assertTrue(direct.items[2].detail.contains("14 / 14"))
        assertTrue(direct.items[3].detail.contains("5 / 5"))

        val enabled = prefs.copy(useProxy = true)
        val proxy = resolveNetworkPolicy(enabled, ProxySettings("http://127.0.0.1:8080", "private-user", "private-password"))
        val throughProxy = diagnoseTorrentNetwork(enabled, TorrentNetwork.WIFI, Result.success(proxy), probes)
        assertTrue(throughProxy.items[0].detail.contains("代理端口"))
        assertTrue(throughProxy.items[3].detail.contains("已自动关闭"))
        assertEquals(5, probes.discoveryCalls.get())
        assertEquals(1, probes.proxyCalls.get())

        val guarded = diagnoseTorrentNetwork(enabled, TorrentNetwork.MOBILE, Result.success(proxy), probes)
        assertEquals("warn", guarded.level)
        assertTrue(guarded.items[1].detail.contains("磁力任务会暂停"))
        assertEquals(28, probes.nodeCalls.get())
        assertEquals(1, probes.proxyCalls.get())
        val failed = diagnoseTorrentNetwork(enabled, TorrentNetwork.WIFI,
            Result.failure(IllegalStateException("private-password SOCKS5")), probes)
        assertEquals("error", failed.level)
        val banned = Regex("\\b(?:DHT|UDP|TCP|HTTP|HTTPS|Tracker|SOCKS5|IP)\\b|private-user|private-password", RegexOption.IGNORE_CASE)
        for (report in listOf(direct, throughProxy, guarded, failed)) {
            assertEquals(expected, report.items.map { it.title })
            assertTrue(report.summary.any { it in '一'..'龥' })
            assertFalse(banned.containsMatchIn(report.toString()))
        }
    }

    @Test
    fun systemProxyOnlyAllowsTheFakeIpRange() {
        for (value in listOf("198.18.0.0", "198.18.0.1", "198.19.255.255")) {
            val address = InetAddress.getByName(value)
            assertFalse(value, isPublicAddress(address, allowFakeIp = false))
            assertTrue(value, isPublicAddress(address, allowFakeIp = true))
        }
        for (value in listOf("192.168.1.1", "10.0.0.1", "127.0.0.1", "100.64.0.1", "169.254.0.1",
            "172.16.0.1", "198.51.100.1", "::1", "fd00::1")) {
            val address = InetAddress.getByName(value)
            assertFalse(value, isPublicAddress(address))
            assertFalse(value, isPublicAddress(address, allowFakeIp = true))
        }
        val public = InetAddress.getByName("1.1.1.1")
        assertTrue(isPublicAddress(public))
        assertTrue(isPublicAddress(public, allowFakeIp = true))
    }

    @Test
    fun networkDiagnosisDescribesTheSystemProxyAndPassesTheAddressPolicyToProbes() {
        val prefs = TorrentPreferences()
        val ordinary = resolveNetworkPolicy(prefs)
        val throughSystem = resolveNetworkPolicy(prefs, allowFakeIp = true)
        assertFalse(ordinary.allowFakeIp)
        assertTrue(throughSystem.allowFakeIp)
        assertFalse(ordinary == throughSystem)
        val probes = object : TorrentNetworkProbes {
            override fun proxy(proxy: TorrentProxy) = false
            override fun tracker(url: String, policy: TorrentNetworkPolicy) = policy.allowFakeIp
            override fun bootstrap(entry: String, allowFakeIp: Boolean) = allowFakeIp
        }
        val report = diagnoseTorrentNetwork(prefs, TorrentNetwork.WIFI, Result.success(throughSystem), probes,
            vpnActive = true)
        assertEquals("已连接无线网络（已开启系统代理通道）。", report.items.single { it.title == "当前网络" }.detail)
        assertEquals("ok", report.level)
        assertTrue(report.items[2].detail.contains("14 / 14"))
        assertTrue(report.items[3].detail.contains("5 / 5"))
        val visibleText = report.items.flatMap { listOf(it.title, it.detail) } + report.summary
        assertTrue(visibleText.none { Regex("[A-Za-z]").containsMatchIn(it) })
    }

    @Test
    fun diagnosisBoundsConcurrentUnresponsiveProbes() {
        val prefs = TorrentPreferences()
        val stalled = object : TorrentNetworkProbes {
            private fun waitForTimeout(): Boolean {
                Thread.sleep(10_000)
                return false
            }
            override fun proxy(proxy: TorrentProxy) = waitForTimeout()
            override fun tracker(url: String, policy: TorrentNetworkPolicy) = waitForTimeout()
            override fun bootstrap(entry: String, allowFakeIp: Boolean) = waitForTimeout()
        }
        val start = System.nanoTime()
        val result = diagnoseTorrentNetwork(prefs, TorrentNetwork.WIFI, Result.success(resolveNetworkPolicy(prefs)), stalled)
        assertTrue((System.nanoTime() - start) / 1_000_000 < 5000)
        assertEquals("warn", result.level)
        assertTrue(result.items[2].detail.contains("0 / 14"))
        assertTrue(result.items[3].detail.contains("0 / 5"))
    }

    private class TestProbes : TorrentNetworkProbes {
        val nodeCalls = AtomicInteger()
        val proxyCalls = AtomicInteger()
        val discoveryCalls = AtomicInteger()
        override fun proxy(proxy: TorrentProxy) = proxyCalls.incrementAndGet() > 0
        override fun tracker(url: String, policy: TorrentNetworkPolicy) = nodeCalls.incrementAndGet() > 0
        override fun bootstrap(entry: String, allowFakeIp: Boolean) = discoveryCalls.incrementAndGet() > 0
    }

    private fun fileInfo() = mapOf("name" to "clip.bin", "piece length" to 16_384,
        "length" to 5L, "pieces" to ByteArray(20) { 1 })

    private fun v2Info(size: Long, root: String) =
        mapOf("name" to "clip.bin", "piece length" to 16_384, "meta version" to 2, "file tree" to
            mapOf("clip.bin" to mapOf("" to mapOf("length" to size, "pieces root" to root))))

    private fun multiInfo(files: List<Map<String, Any>>) =
        mapOf("name" to "Bundle", "piece length" to 16_384, "pieces" to ByteArray(20), "files" to files)

    private fun file(vararg path: String) = mapOf("path" to path.toList(), "length" to 1L)

    private fun torrent(info: Map<String, Any>, top: Map<String, Any> = emptyMap()) = bencode(top + ("info" to info))

    private fun hash(algorithm: String, value: Any) = MessageDigest.getInstance(algorithm).digest(bencode(value)).hex()

    private fun bencode(value: Any): ByteArray = ByteArrayOutputStream().apply { writeValue(value) }.toByteArray()

    private fun OutputStream.writeValue(value: Any) {
        when (value) {
            is String -> writeValue(value.toByteArray(Charsets.UTF_8))
            is ByteArray -> {
                write("${value.size}:".toByteArray())
                write(value)
            }
            is Number -> write("i${value}e".toByteArray())
            is Map<*, *> -> {
                write('d'.code)
                value.entries.sortedBy { it.key as String }.forEach {
                    writeValue(checkNotNull(it.key))
                    writeValue(checkNotNull(it.value))
                }
                write('e'.code)
            }
            is List<*> -> {
                write('l'.code)
                value.forEach { writeValue(checkNotNull(it)) }
                write('e'.code)
            }
            else -> error("Unexpected fixture field")
        }
    }
}
