package cn.shiying.workshop

import cn.shiying.workshop.torrent.MAX_RESUME_BYTES
import cn.shiying.workshop.torrent.TorrentCheckpoint
import cn.shiying.workshop.torrent.TorrentFileEntry
import cn.shiying.workshop.torrent.TorrentSource
import cn.shiying.workshop.torrent.TorrentTask
import cn.shiying.workshop.torrent.TorrentTaskPolicy
import cn.shiying.workshop.torrent.contentStateAfterPause
import cn.shiying.workshop.torrent.contentStateAfterResume
import cn.shiying.workshop.torrent.mergeProgress
import cn.shiying.workshop.torrent.saveTorrentCheckpoint
import cn.shiying.workshop.torrent.selectedTorrentBytes
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File

class TorrentCheckpointProgressTest {
    @get:Rule val temp = TemporaryFolder()

    @Test
    fun pauseSaveRequiresBothCompletionAndSuccessfulPersistence() {
        val file = File(temp.newFolder(), "resume.bin")
        val previous = byteArrayOf(1, 3, 5)
        val successful = TorrentCheckpoint()
        assertFalse(successful.awaitCompletion(0))
        assertFalse(successful.awaitSaved(0))
        successful.complete(saveTorrentCheckpoint(file, previous))
        assertTrue(successful.awaitCompletion(0))
        assertTrue(successful.awaitSaved(0))
        assertArrayEquals(previous, file.readBytes())

        for (invalid in listOf(ByteArray(0), ByteArray(MAX_RESUME_BYTES + 1))) {
            val rejected = TorrentCheckpoint()
            rejected.complete(saveTorrentCheckpoint(file, invalid))
            assertTrue(rejected.awaitCompletion(0))
            assertFalse(rejected.awaitSaved(0))
            assertArrayEquals(previous, file.readBytes())
        }

        val nativeFailure = TorrentCheckpoint()
        nativeFailure.complete(false)
        nativeFailure.complete(true)
        assertTrue(nativeFailure.awaitCompletion(0))
        assertFalse(nativeFailure.awaitSaved(0))

        val occupied = temp.newFolder()
        val foreign = File(occupied, "older.bin").apply { writeBytes(previous) }
        assertFalse(saveTorrentCheckpoint(occupied, byteArrayOf(8)))
        assertArrayEquals(previous, foreign.readBytes())

        val newer = byteArrayOf(2, 4, 6)
        assertTrue(saveTorrentCheckpoint(file, newer))
        assertArrayEquals(newer, file.readBytes())
        assertEquals(listOf(file.name), file.parentFile!!.list().orEmpty().toList())
    }

    @Test
    fun identicalOrResetPollsDoNotWriteAndPauseResumeKeepsKnownProgress() {
        val original = TorrentTask("sample", "file", "Example", TorrentSource(),
            TorrentTaskPolicy("stop", 1.0, 30, manifest = true), contentState = "downloading",
            selectedBytes = 1_000, downloadedBytes = 300, uploadedBytes = 20, updatedAt = 5)
        repeat(100) { step ->
            val sample = original.copy(downloadedBytes = step.toLong(), uploadedBytes = 0, updatedAt = 100L + step)
            assertNull(original.mergeProgress(sample))
            val frozen = checkNotNull(original.mergeProgress(sample, force = true))
            val paused = frozen.copy(userIntent = "pause", contentState = frozen.contentStateAfterPause())
            val resumed = paused.copy(userIntent = "run", contentState = checkNotNull(paused.contentStateAfterResume()))
            assertEquals(300L, resumed.downloadedBytes)
            assertEquals(20L, resumed.uploadedBytes)
            assertEquals("queued", resumed.contentState)
        }
        val fresh = original.copy(downloadedBytes = 500, uploadedBytes = 25, seedingSeconds = 1.5,
            contentState = "metadata", updatedAt = 105)
        val merged = checkNotNull(original.mergeProgress(fresh))
        assertEquals(500L, merged.downloadedBytes)
        assertEquals(25L, merged.uploadedBytes)
        assertEquals(1.5, merged.seedingSeconds, 0.0)
        assertEquals(105L, merged.updatedAt)
        assertEquals(original.contentState, merged.contentState)
        assertNull(merged.mergeProgress(fresh.copy(updatedAt = 106)))
    }

    @Test
    fun fullSelectionOfTenThousandFilesReadsEachEntryOnce() {
        var indexedReads = 0
        val files = object : AbstractList<TorrentFileEntry>() {
            override val size = 10_000
            override fun get(index: Int): TorrentFileEntry {
                indexedReads++
                return TorrentFileEntry(index, "$index.bin", "", index.toLong(), isPad = index == lastIndex)
            }
        }
        val indices = (0 until files.lastIndex).toSet()
        assertEquals(49_985_001L, selectedTorrentBytes(files, indices))
        assertEquals(files.size, indexedReads)
        for (invalid in listOf(emptySet(), indices + files.lastIndex, indices + files.size)) {
            assertThrows(IllegalArgumentException::class.java) { selectedTorrentBytes(files, invalid) }
        }
    }
}
