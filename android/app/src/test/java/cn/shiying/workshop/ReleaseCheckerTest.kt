package cn.shiying.workshop

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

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
            "https://github.com/bielit/shiying-workshop/releases/tag/v0.3.0",
            safeReleaseUrl("https://github.com/bielit/shiying-workshop/releases/tag/v0.3.0"),
        )
        assertEquals(RELEASES_URL, safeReleaseUrl("https://evil.example.com/apk"))
        assertEquals("a\nb", summarizeReleaseNotes("  a \n\n b \n"))
    }

    @Test
    fun parsesReleasePayloadJson() {
        val raw = """
            {
              "tag_name": "v0.3.0",
              "html_url": "https://github.com/bielit/shiying-workshop/releases/tag/v0.3.0",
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
