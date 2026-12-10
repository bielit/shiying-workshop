package cn.shiying.workshop

import cn.shiying.workshop.torrent.TorrentFileEntry
import cn.shiying.workshop.torrent.TorrentPreferences
import cn.shiying.workshop.ui.filterTorrentFiles
import cn.shiying.workshop.ui.hasUnsavedTorrentChanges
import cn.shiying.workshop.ui.torrentSelectionSummary
import cn.shiying.workshop.ui.torrentWaitingDiagnosis
import cn.shiying.workshop.ui.updateTorrentSelection
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class TorrentUiHelperTest {
    private val magnet = "magnet:?xt=urn:btih:" + "a".repeat(40)
    private val files = listOf(
        TorrentFileEntry(0, "讲座/第一集.MP4", "讲座/第一集.mp4", 120),
        TorrentFileEntry(1, "讲座/讲义.pdf", "讲座/讲义.pdf", 30),
        TorrentFileEntry(2, "音乐/第一集.mp4", "音乐/第一集.mp4", 50),
        TorrentFileEntry(3, ".pad/占位.mp4", ".pad/占位.mp4", 10, isPad = true),
        TorrentFileEntry(4, "讲座/空文件.txt", "讲座/空文件.txt", 0),
        TorrentFileEntry(5, "讲座/v1.2/说明", "讲座/v1.2/说明", 30),
    )

    @Test fun extractsPlainMagnetAndTrimsWhitespace() {
        assertEquals(magnet, extractMagnetLink(magnet))
        val mixedCase = magnet.replace("magnet", "MaGnEt")
        assertEquals(mixedCase, extractMagnetLink("  \t$mixedCase\r\n"))
        assertTrue(startsWithMagnet("  \n$mixedCase"))
    }

    @Test fun extractsMagnetFromSharedTextAndPreservesParameters() {
        val link = "$magnet&dn=示例%20视频&tr=https%3A%2F%2Fexample.org%2Fa"
        assertEquals(link, extractMagnetLink("视频与文件 https://example.com/\n分享：『$link』，请查看。"))
        assertEquals(magnet, extractMagnetLink("下载地址 ($magnet)."))
        assertEquals(magnet, extractMagnetLink("magnet:?xt=坏链接 备用：$magnet"))
    }

    @Test fun rejectsOrdinaryLinksAndInvalidMagnets() {
        assertNull(extractMagnetLink("示例 https://example.com/video.mp4"))
        assertNull(extractMagnetLink("https://example.com/?target=$magnet"))
        assertNull(extractMagnetLink("https://example.com/path:$magnet"))
        assertNull(extractMagnetLink("magnet:?dn=示例"))
        assertFalse(startsWithMagnet("网页 $magnet"))
    }

    @Test fun waitingDiagnosisCoversFiveBranchesWithoutJargon() {
        val diagnoses = listOf(
            torrentWaitingDiagnosis(20, 3, true) to
                "已连接 3 个分享来源，正在等待文件清单。",
            torrentWaitingDiagnosis(10, 0, true) to
                "已通过代理找到 10 个可能的下载来源，目前还没有分享者回应。这条资源可能已无人分享。",
            torrentWaitingDiagnosis(10, 0, false) to
                "已找到 10 个可能的下载来源，目前还没有分享者回应。可以稍后重试，或在磁力设置里开启代理后再试。",
            torrentWaitingDiagnosis(9, 0, true) to
                "通过当前代理暂未找到下载来源。请检查代理是否支持磁力下载，或在磁力设置里关闭代理后重试。",
            torrentWaitingDiagnosis(9, 0, false) to
                "暂未找到下载来源。可以在磁力设置里做一次网络体检，或换个网络重试。",
        )
        for ((actual, expected) in diagnoses) {
            assertEquals(expected, actual)
            assertFalse(Regex("[A-Za-z]").containsMatchIn(actual))
        }
        assertEquals(diagnoses[0].first, torrentWaitingDiagnosis(0, 3, false))
    }

    @Test fun unsavedTorrentSettingsCompareDraftValuesAndIgnoreRefreshTimestamp() {
        val saved = TorrentPreferences(trackers = listOf("https://one.example.com/announce"), trackersUpdatedAt = 123L)
        assertFalse(hasUnsavedTorrentChanges(saved, saved.copy()))
        assertFalse(hasUnsavedTorrentChanges(saved, saved.copy(trackersUpdatedAt = 456L)))
        for (draft in listOf(
            saved.copy(wifiOnly = false),
            saved.copy(useProxy = true),
            saved.copy(seedMode = "moderate"),
            saved.copy(shareRatio = 2.0),
            saved.copy(seedMinutes = 10),
            saved.copy(uploadLimitKbps = 700),
            saved.copy(downloadLimitKbps = 800),
            saved.copy(trackers = listOf("https://two.example.com/announce")),
            saved.copy(trackers = emptyList()),
            null,
        )) {
            assertTrue(hasUnsavedTorrentChanges(saved, draft))
        }
    }

    @Test fun filtersByPathWordsAndFileExtensionAndSkipsPadding() {
        assertEquals(listOf(0), filterTorrentFiles(files, "讲座 第一集", " .mP4 ").map { it.fileIndex })
        assertEquals(listOf(0, 2), filterTorrentFiles(files, "", "mp4").map { it.fileIndex })
        assertEquals(listOf(0, 1, 4, 5), filterTorrentFiles(files, "讲座", "").map { it.fileIndex })
        assertTrue(filterTorrentFiles(files, "", "2/说明").isEmpty())
    }

    @Test fun filteringAndBulkChangesPreserveHiddenSelectionsAndSummarizeAllFiles() {
        val video = filterTorrentFiles(files, "讲座", "mp4")
        val initial = setOf(0, 1, 2)
        assertEquals(3 to 200L, torrentSelectionSummary(files, initial))
        val unchecked = updateTorrentSelection(initial, video, false)
        assertEquals(setOf(1, 2), unchecked)
        assertEquals(2 to 80L, torrentSelectionSummary(files, unchecked))
        assertEquals(initial, updateTorrentSelection(unchecked, video, true))
        assertEquals(1 to 0L, torrentSelectionSummary(files, setOf(3, 4, 999)))
    }
}
