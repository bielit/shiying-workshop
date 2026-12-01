package cn.shiying.workshop

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import java.io.File

class MediaModelsTest {
    @Test fun extractsXVariantsNormalizesPostAndRetainsSelectedVideo() {
        val links = extractLinks("看看 https://mobile.twitter.com/author/status/123/video/2?s=20，" +
            "还有 https://www.x.com/author/status/123。")
        assertEquals(listOf(SourceLink("https://x.com/i/web/status/123", true, "2")), links)
        assertEquals("https://x.com/i/web/status/123/video/2", links.single().selectedUrl)
    }

    @Test fun preservesDirectQueriesAndChecksTheActualHost() {
        val links = extractLinks("(https://media.example.org/clip.mp4?sig=one%2Ftwo&size=3) " +
            "https://x.com.example.org/u/status/123 https://x.com@evil.example.org/u/status/123")
        assertEquals(listOf(
            SourceLink("https://media.example.org/clip.mp4?sig=one%2Ftwo&size=3", false),
            SourceLink("https://x.com.example.org/u/status/123", false)
        ), links)
        assertTrue(extractLinks("只有文字和 ftp://example.org/video").isEmpty())
    }

    @Test fun loadsAllSixPresetsAndAppliesGifSpecificLimits() {
        val presets = loadPresets(contract("presets.v1.json"))
        assertEquals(6, presets.size)
        assertEquals(setOf("mp4_hd", "mp4_chat", "audio_mp3", "audio_m4a", "gif_clip", "source_copy"),
            presets.map { it.id }.toSet())
        assertTrue(presets.first { it.id == "source_copy" }.specs.isEmpty())
        val fps = presets.first { it.id == "gif_clip" }.specs.first { it.key == "fps" }
        assertEquals(12L, fps.default)
        assertEquals(30L, fps.read("30"))
        assertThrows(WorkshopException::class.java) { fps.read("31") }
    }

    @Test fun sharedErrorsAndUiStatesHaveChineseLabels() {
        val errors = contract("errors.zh-CN.json").getJSONObject("errors")
        assertEquals("链接看起来不完整。", errors.getJSONObject("INVALID_URL").text("message"))
        assertEquals("这个版本已变更。", errors.getJSONObject("FORMAT_CHANGED").text("message"))
        assertEquals("正在下载", stateLabel("downloading"))
        assertEquals("已暂停", stateLabel("paused"))
        assertEquals("等待更新", stateLabel("unknown"))
    }

    private fun contract(name: String): JSONObject {
        val file = generateSequence(File(System.getProperty("user.dir")).absoluteFile) { it.parentFile }
            .map { File(it, "shared/contracts/$name") }.firstOrNull { it.isFile }
            ?: error("找不到共享契约 $name")
        return JSONObject(file.readText(Charsets.UTF_8))
    }
}
