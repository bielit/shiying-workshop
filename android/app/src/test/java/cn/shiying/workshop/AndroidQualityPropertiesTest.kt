package cn.shiying.workshop

import cn.shiying.workshop.data.LocalJob
import cn.shiying.workshop.data.MediaPublisher
import cn.shiying.workshop.data.isUnreferencedPrivateInput
import cn.shiying.workshop.data.referencedConversionInputs
import cn.shiying.workshop.engine.ProxySettings
import cn.shiying.workshop.torrent.TorrentFileEntry
import cn.shiying.workshop.torrent.TorrentPreferences
import cn.shiying.workshop.torrent.TorrentSource
import cn.shiying.workshop.torrent.TorrentTask
import cn.shiying.workshop.torrent.TorrentTaskPolicy
import cn.shiying.workshop.torrent.contentStateAfterPause
import cn.shiying.workshop.torrent.contentStateAfterResume
import cn.shiying.workshop.torrent.isPublicAddress
import cn.shiying.workshop.torrent.matchesTorrentHashes
import cn.shiying.workshop.torrent.resolveNetworkPolicy
import cn.shiying.workshop.torrent.trackersForTask
import cn.shiying.workshop.torrent.validateTorrentFiles
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.net.InetAddress
import java.util.Random
import java.util.UUID

class AndroidQualityPropertiesTest {
    @get:Rule val temp = TemporaryFolder()
    private val random = Random(20261211L)

    @Test
    fun twoHundredHostileDisplayNamesRemainSinglePortableFilenames() {
        val root = temp.newFolder().canonicalFile
        val reserved = listOf("CON", "PRN", "Aux", "nul", "COM0", "com7", "COM¹", "Lpt9", "LPT²", "CONIN$", "CONOUT$")
        val pieces = listOf("影", "🎬", "e\u0301", " ", "a", "💿", "\u0000", "\u202e", "\ud800", "*", "\\", "/")
        val reservedStem = Regex("CON|PRN|AUX|NUL|(?:COM|LPT)[0-9¹²³]|CONIN\\$|CONOUT\\$", RegexOption.IGNORE_CASE)
        repeat(200) { i ->
            val noise = buildString { repeat(160 + random.nextInt(120)) { append(pieces[random.nextInt(pieces.size)]) } }
            val raw = when (i % 5) {
                0 -> "$noise.ext"
                1 -> "${reserved[(i / 5) % reserved.size]} .mp4"
                2 -> "$i<>:\"|?*#\u0007\u202e\ud800.txt"
                3 -> "../..\\外部/$noise/结尾.\u0000mp4"
                else -> listOf("..", ".", "/", "\\", "   ", "C:\\Windows\\..\\NUL.txt")[random.nextInt(6)]
            }
            val cleaned = MediaPublisher.safeFileName(raw)
            val label = "filename sample $i"
            assertTrue(label, cleaned.isNotBlank() && cleaned !in listOf(".", ".."))
            assertTrue(label, cleaned.toByteArray(Charsets.UTF_8).size <= 179)
            assertFalse(label, cleaned.any { it.isISOControl() || it in "/\\:*?\"<>|#\u202e" })
            assertFalse(label, cleaned.codePoints().anyMatch { it in 0xd800..0xdfff })
            assertFalse(label, cleaned.last() in ". ")
            assertFalse(label, reservedStem.matches(cleaned.substringBefore('.').trimEnd()))
            assertEquals(label, root, File(root, cleaned).canonicalFile.parentFile)
        }
        assertEquals("旅行片段 01.mp4", MediaPublisher.safeFileName("旅行片段 01.mp4"))
    }

    @Test
    fun normalizesProxyEndpointsAndAcceptsSeparateCredentials() {
        repeat(60) {
            val port = 1 + random.nextInt(65535)
            val host = listOf("127.0.0.1", "proxy.local", "[2001:db8::42]")[it % 3]
            val scheme = listOf("", "HTTP://", "socks5://", "socks5h://")[it % 4]
            val slashes = "/".repeat(it % 4)
            val proxy = ProxySettings("$scheme$host:$port$slashes", "用户 +@/%", "pass:字@/?#%")
            assertEquals("${if (scheme.isEmpty()) "http://" else scheme.lowercase()}$host:$port", proxy.endpoint().toString())
            val route = resolveNetworkPolicy(TorrentPreferences(useProxy = true), proxy).proxy!!
            assertEquals(proxy.username, route.username)
            assertEquals(proxy.password, route.password)
        }
        assertEquals(1, ProxySettings("localhost:1/").endpoint().port)
        assertEquals(65535, ProxySettings("http://localhost:65535/").endpoint().port)
    }

    @Test
    fun rejectsProxyInjectionAndInvalidAuthorities() {
        val endpoint = "http://127.0.0.1:7890"
        val bad = listOf("/x", "//x/", "/%2f/", "?", "/?x=1", "#", "/#x", "\\", "/\\evil", "%0d", "%40")
            .map { ProxySettings(endpoint + it) } +
            listOf("http://", "http://:7890", "localhost", "localhost:0", "localhost:65536", "localhost:-1",
                "localhost:+1", "localhost:1:2", "-bad.example:80", "a..b:9", "bad host:9", "999.0.0.1:9",
                "http://user:secret@host:7890", "http://[not-ipv6]:80", "file://host:80").map { ProxySettings(it) } +
            listOf(ProxySettings(endpoint, "bad:user", "pass"), ProxySettings(endpoint, "", "pass"))
        for (proxy in bad) assertThrows(WorkshopException::class.java) { proxy.endpoint() }
        for (control in ('\u0000'..'\u001f') + ('\u007f'..'\u009f')) {
            assertThrows(WorkshopException::class.java) { ProxySettings("$control$endpoint/").endpoint() }
            assertThrows(WorkshopException::class.java) { ProxySettings("$endpoint/$control").endpoint() }
            assertThrows(WorkshopException::class.java) { ProxySettings(endpoint, "u$control", "pass").endpoint() }
            assertThrows(WorkshopException::class.java) { ProxySettings(endpoint, "user", "p$control").endpoint() }
        }
    }

    @Test
    fun onlyUnreferencedManagedRegularConversionCopiesAreEligibleForDeletion() {
        val inputs = temp.newFolder("shiying_inputs").canonicalFile
        val originals = temp.newFolder("originals")
        val states = listOf("queued", "running", "pausing", "paused", "cancelling", "completed", "failed", "cancelled")
        val retained = states.filterNot { it == "completed" }.toSet()
        val jobs = mutableListOf<LocalJob>()
        val files = states.map { state ->
            val file = File(inputs, "${id()}.mp4").apply { writeText(state) }
            jobs += localJob("local", state, file)
            file
        }
        val shared = File(inputs, id()).apply { writeText("shared") }
        jobs += localJob("local", "completed", shared)
        jobs += localJob("local", "paused", File(inputs, "./${shared.name}"))
        val unqueued = File(inputs, id()).apply { writeText("unqueued") }
        jobs += localJob("file", "queued", unqueued)
        val original = File(originals, unqueued.name).apply { writeText("original") }
        val unrelated = File(inputs, "note.mp4").apply { writeText("unrelated") }
        val unknownSuffix = File(inputs, "${id()}.other.mp4").apply { writeText("unknown") }
        val directory = File(inputs, id()).apply { mkdir() }
        val nested = File(directory, "${id()}.mp4").apply { writeText("nested") }
        val refs = referencedConversionInputs(jobs)
        assertEquals(files.zip(states).filter { it.second in retained }.map { it.first }.toSet() + shared, refs)
        files.zip(states).forEach { (file, state) ->
            assertEquals(state, state !in retained, isUnreferencedPrivateInput(inputs, file, refs))
        }
        assertTrue(isUnreferencedPrivateInput(inputs, unqueued, refs))
        for (other in listOf(shared, original, unrelated, unknownSuffix, directory, nested, File(inputs, "${id()}.mp4"))) {
            assertFalse(other.name, isUnreferencedPrivateInput(inputs, other, refs))
        }
    }

    @Test
    fun privateTorrentsNeverInheritPublicTrackersAcrossRoutes() {
        repeat(80) {
            val originals = List(1 + random.nextInt(5)) { "https://tracker$it.example.com/announce" }
            val catalog = List(1 + random.nextInt(10)) { "https://public$it.example.com/announce" }
            val prefs = TorrentPreferences(useProxy = random.nextBoolean(), trackers = catalog)
            val route = resolveNetworkPolicy(prefs, ProxySettings("127.0.0.1:7890"))
            val supplied = originals + originals.shuffled(random)
            assertEquals(originals, route.trackersForTask(supplied, isPrivate = true))
            assertEquals(originals + catalog, route.trackersForTask(supplied, isPrivate = false))
            assertTrue(route.trackersForTask(emptyList(), isPrivate = true).isEmpty())
        }
    }

    @Test
    fun multiFileTorrentPathsStayUnderTheirPayloadRoot() {
        val root = temp.newFolder().canonicalFile
        val bad = listOf("../escape", "/absolute", "C:/outside", "dir\\outside", "dir/../outside",
            "dir//empty", "dir/./same", "dir/COM1.txt", "dir/\u0000hidden")
        repeat(100) { i ->
            val folder = "group-${random.nextInt(1000)}"
            val good = listOf("$folder/影-$i.mp4", "$folder/sub/track-$i.m4a", "readme-$i.txt")
            fun entries(paths: List<String>) = paths.mapIndexed { index, path ->
                TorrentFileEntry(index, path, "", index.toLong())
            }
            val validated = validateTorrentFiles(entries(good))
            assertEquals(good, validated.map { it.relPath })
            assertEquals(good.size, validated.map { it.normKey }.toSet().size)
            assertTrue(validated.all { File(root, it.relPath).canonicalFile.toPath().startsWith(root.toPath()) })
            assertThrows(IllegalArgumentException::class.java) {
                validateTorrentFiles(entries(good + bad[i % bad.size]))
            }
        }
    }

    @Test
    fun fakeIpIsOnlyAllowedWithTheVpnFlagEvenWhenAStaticProxyExists() {
        fun ip(first: Int, second: Int) = InetAddress.getByAddress(byteArrayOf(
            first.toByte(), second.toByte(), random.nextInt(256).toByte(), random.nextInt(256).toByte()))
        repeat(100) { i ->
            val fake = ip(198, 18 + random.nextInt(2))
            val private = ip(10, random.nextInt(256))
            val prefs = TorrentPreferences(useProxy = i % 2 == 0)
            for (vpnActive in listOf(false, true)) {
                val route = resolveNetworkPolicy(prefs, ProxySettings("127.0.0.1:8080"), allowFakeIp = vpnActive)
                assertEquals(vpnActive, isPublicAddress(fake, route.allowFakeIp))
                assertFalse(isPublicAddress(private, route.allowFakeIp))
            }
        }
    }

    @Test
    fun resumeCheckpointMustMatchEveryKnownTorrentHash() {
        repeat(90) { i ->
            fun hash(size: Int) = buildString { repeat(size) { append("0123456789abcdef"[random.nextInt(16)]) } }
            val v1 = if (i % 3 != 0) hash(40) else null
            val v2 = if (i % 3 != 1) hash(64) else null
            val task = torrentTask().copy(infohashV1 = v1, infohashV2 = v2)
            assertTrue(task.matchesTorrentHashes(v1, v2))
            if (v1 != null) {
                assertFalse(task.matchesTorrentHashes(null, v2))
                assertFalse(task.matchesTorrentHashes("0".repeat(40).takeUnless { it == v1 } ?: "1".repeat(40), v2))
            }
            if (v2 != null) {
                assertFalse(task.matchesTorrentHashes(v1, null))
                assertFalse(task.matchesTorrentHashes(v1, "0".repeat(64).takeUnless { it == v2 } ?: "1".repeat(64)))
            }
        }
    }

    @Test
    fun pauseAndResumePreserveOnlyLegalTorrentTransitions() {
        val resumable = mapOf("metadata" to "metadata", "queued" to "queued", "downloading" to "queued",
            "publishing" to "queued", "published" to "published")
        val terminalOrWaiting = listOf("cancelled", "failed", "awaiting_selection")
        repeat(100) { i ->
            val (state, expectedPaused) = resumable.entries.elementAt(i % resumable.size)
            val running = torrentTask().copy(contentState = state, shareState = if (state == "published") "seeding" else "none")
            assertNull(running.contentStateAfterResume())
            val paused = running.copy(contentState = running.contentStateAfterPause(), userIntent = "pause")
            assertEquals(expectedPaused, paused.contentState)
            assertEquals(expectedPaused, paused.contentStateAfterResume())
            assertNull(paused.copy(userIntent = "cancel").contentStateAfterResume())
            assertNull(paused.copy(contentState = terminalOrWaiting[random.nextInt(terminalOrWaiting.size)]).contentStateAfterResume())
            assertNull(paused.copy(contentState = "published", shareState = "stopped_manual").contentStateAfterResume())
            val failed = paused.copy(contentState = "failed", errorCode = "download")
            assertEquals("queued", failed.contentStateAfterResume())
            assertNull(failed.copy(policy = failed.policy.copy(manifest = false)).contentStateAfterResume())
            assertNull(failed.copy(errorCode = "publish").contentStateAfterResume())
            assertNull(failed.copy(userIntent = "cancel").contentStateAfterResume())
        }
    }

    private fun id() = UUID(random.nextLong(), random.nextLong()).toString()

    private fun localJob(kind: String, state: String, input: File) =
        LocalJob(id(), "batch", "sample", kind, state, "", 0, JSONObject().put("input", input.path), JSONObject())

    private fun torrentTask() = TorrentTask("sample", "file", "Example", TorrentSource(),
        TorrentTaskPolicy("stop", 1.0, 30, manifest = true))
}
