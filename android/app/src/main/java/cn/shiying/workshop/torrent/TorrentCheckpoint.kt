package cn.shiying.workshop.torrent

import java.io.File
import java.io.FileOutputStream
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.util.concurrent.CompletableFuture
import java.util.concurrent.TimeUnit
import java.util.concurrent.TimeoutException

internal const val MAX_RESUME_BYTES = 16 * 1024 * 1024

internal class TorrentCheckpoint {
    private val result = CompletableFuture<Boolean>()

    fun complete(success: Boolean) {
        result.complete(success)
    }

    fun awaitCompletion(millis: Long): Boolean = await(millis) != null

    fun awaitSaved(millis: Long): Boolean = await(millis) == true

    private fun await(millis: Long): Boolean? = try {
        result.get(millis, TimeUnit.MILLISECONDS)
    } catch (_: TimeoutException) {
        null
    }
}

internal fun saveTorrentCheckpoint(file: File, bytes: ByteArray): Boolean {
    if (bytes.isEmpty() || bytes.size > MAX_RESUME_BYTES) return false
    return runCatching {
        val parent = checkNotNull(file.parentFile)
        val temp = Files.createTempFile(parent.toPath(), "resume-", ".tmp")
        try {
            FileOutputStream(temp.toFile()).use { output ->
                output.write(bytes)
                output.fd.sync()
            }
            Files.move(temp, file.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
        } finally {
            Files.deleteIfExists(temp)
        }
    }.isSuccess
}
