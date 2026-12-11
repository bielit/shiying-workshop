package cn.shiying.workshop

import cn.shiying.workshop.engine.ProxySettings
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test
import org.json.JSONObject
import java.io.File
import java.net.Proxy

class ReleaseCheckerTest {
    @Test
    fun comparesSemanticVersionsAndGuardsReleaseUrls() {
        assertEquals(listOf(0, 3, 0), parseVersionTuple("v0.3.0"))
        assertEquals(listOf(3, 0, 0), parseVersionTuple("3.0"))
        assertTrue(isNewerVersion("0.3.0", "0.2.2"))
        assertTrue(isNewerVersion("3.0.0", "0.3.0"))
        assertFalse(isNewerVersion("0.2.2", "0.2.2"))
        assertFalse(isNewerVersion("0.2.1", "0.2.2"))
        assertEquals(
            "https://github.com/bielit/zhicun/releases/tag/v0.3.0",
            safeReleaseUrl("https://github.com/bielit/zhicun/releases/tag/v0.3.0"),
        )
        assertEquals(RELEASES_URL, safeReleaseUrl("https://evil.example.com/apk"))
        assertEquals(
            "https://github.com:443/bielit/zhicun/releases/tag/v0.3.0",
            safeReleaseUrl("https://github.com:443/bielit/zhicun/releases/tag/v0.3.0"),
        )
        listOf(
            "https://github.com/bielit/shiying-workshop/releases/tag/v0.3.0",
            "$RELEASES_URL-other",
            "$PROJECT_URL/issues",
            "$RELEASES_URL/../issues",
            "$RELEASES_URL/%2e%2e/issues",
            "$RELEASES_URL%2f../issues",
            RELEASES_URL.replace("github.com", "github.com:8443"),
            RELEASES_URL.replace("github.com", "github.com:bad"),
        ).forEach { assertEquals(RELEASES_URL, safeReleaseUrl(it)) }
        assertEquals("a\nb", summarizeReleaseNotes("  a \n\n b \n"))
    }

    @Test
    fun sharesVersionContractWithDesktop() {
        val fixtures = File("../../shared/tests/fixtures/update_versions.tsv")
        fixtures.forEachLine { row ->
            if (!row.startsWith('#')) {
                val (latest, current, validLatest, validCurrent, newer) = row.split('\t')
                assertEquals(row, validLatest == "1", parseVersionTuple(latest).isNotEmpty())
                assertEquals(row, validCurrent == "1", parseVersionTuple(current).isNotEmpty())
                assertEquals(row, newer == "1", isNewerVersion(latest, current))
                if (validLatest == "0") {
                    val payload = JSONObject().put("tag_name", latest).toString()
                    assertThrows(WorkshopException::class.java) { parseLatestReleaseJson(payload, current) }
                }
            }
        }
    }

    @Test
    fun socksCredentialsAreValidatedAndRedirectsCannotDowngrade() {
        val route = "socks5://proxy.example:1080"
        val unauthenticated = releaseHttpClient(ProxySettings(route)) { error("Unexpected system route") }
        assertEquals(Proxy.Type.SOCKS, unauthenticated.proxy?.type())
        assertFalse(unauthenticated.followSslRedirects)
        assertThrows(WorkshopException::class.java) {
            releaseHttpClient(ProxySettings(route, username = "fixture-user", password = "fixture-pass")) {
                error("Unexpected system route")
            }
        }
    }

    @Test
    fun parsesReleasePayloadJson() {
        val raw = """
            {
              "tag_name": "v0.3.0",
              "html_url": "https://github.com/bielit/zhicun/releases/tag/v0.3.0",
              "published_at": "2026-12-11T08:00:00Z",
              "body": "新增磁力下载与关于页面。"
            }
        """.trimIndent()
        val newer = parseLatestReleaseJson(raw, "0.2.2")
        assertTrue(newer.hasUpdate)
        assertEquals("0.3.0", newer.latestVersion)
        assertEquals("2026-12-11", newer.publishedDate)
        assertEquals(PROJECT_URL, newer.projectUrl)

        val current = parseLatestReleaseJson(raw, "0.3.0")
        assertFalse(current.hasUpdate)
    }
}
