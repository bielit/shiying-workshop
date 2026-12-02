package cn.shiying.workshop

import cn.shiying.workshop.engine.RuntimeInstaller
import kotlinx.coroutines.runInterruptible
import org.json.JSONObject
import java.io.File
import java.io.DataInputStream
import java.util.Locale
import java.util.concurrent.TimeUnit

enum class LocalMediaKind { Video, Audio, Unsupported }

data class LocalMediaInfo(val kind: LocalMediaKind, val format: OriginalFormat? = null,
    val duration: Long? = null, val resolution: String? = null, val reason: String? = null) {
    fun allows(preset: String): Boolean = when (kind) {
        LocalMediaKind.Unsupported -> false
        LocalMediaKind.Audio -> preset in audioPresets || preset == "source_copy"
        LocalMediaKind.Video -> preset !in audioPresets || format?.hasAudio == true
    }

    val defaultPreset get() = if (kind == LocalMediaKind.Audio) "audio_m4a" else "mp4_hd"

    companion object {
        private val audioPresets = setOf("audio_mp3", "audio_m4a")

        fun read(report: JSONObject, filename: String, isWebm: Boolean = false): LocalMediaInfo {
            val format = report.optJSONObject("format") ?: JSONObject()
            val demuxers = format.optString("format_name").split(',').toSet()
            val tracks = report.items("streams").filter {
                it.optJSONObject("disposition")?.optInt("attached_pic") != 1 && codecFamily(it.text("codec_name")) != null
            }
            val video = tracks.firstOrNull { it.text("codec_type") == "video" && it.optInt("width") > 0 && it.optInt("height") > 0 }
            val audio = tracks.firstOrNull { it.text("codec_type") == "audio" && it.optInt("channels") > 0 }
            val duration = (sequenceOf(format) + tracks.asSequence()).mapNotNull {
                it.text("duration")?.toDoubleOrNull()?.takeIf { seconds -> seconds.isFinite() && seconds > 0 }
            }.maxOrNull()?.let { (it * 1000).toLong() }
            val staticImage = audio == null && (demuxers.any { it == "image2" || it.endsWith("_pipe") } ||
                ("gif" in demuxers && video?.text("nb_frames")?.toLongOrNull() == 1L) ||
                ("avif" in demuxers && video?.text("nb_frames")?.toLongOrNull() == 1L))
            if (staticImage) return LocalMediaInfo(LocalMediaKind.Unsupported, reason = "这是静态图片，没有可转换的影音轨道。")
            if (video == null && audio == null) {
                return LocalMediaInfo(LocalMediaKind.Unsupported, reason = "文件里没有可读取的视频或音频轨道。")
            }
            val ext = filenameExtension(filename).lowercase(Locale.ROOT)
            val realExt = when {
                "mov" in demuxers -> when (format.optJSONObject("tags")?.optString("major_brand")?.trim()) {
                    "qt" -> "mov"
                    "avif" -> return LocalMediaInfo(LocalMediaKind.Unsupported, reason = "这是静态图片，没有可转换的影音轨道。")
                    else -> if (video == null) "m4a" else "mp4"
                }
                "matroska" in demuxers -> if (isWebm) "webm" else if (video == null) "mka" else "mkv"
                "ogg" in demuxers -> if (video == null && ext != "ogg" && audio?.text("codec_name") == "opus") "opus" else "ogg"
                "mpegts" in demuxers -> "ts"
                "mpeg" in demuxers -> "mpg"
                "asf" in demuxers -> if (video == null) "wma" else "wmv"
                else -> demuxers.firstOrNull { it in simpleExtensions }
            }
            return LocalMediaInfo(if (video != null) LocalMediaKind.Video else LocalMediaKind.Audio,
                OriginalFormat(realExt, video?.text("codec_name"), audio?.text("codec_name"), video != null, audio != null),
                duration, video?.let { "${it.optInt("width")} × ${it.optInt("height")}" })
        }
    }
}

private val simpleExtensions = setOf("avi", "flv", "gif", "mp3", "aac", "wav", "flac", "aiff", "ac3", "eac3", "ape", "amr", "caf")
private val imageDemuxers = listOf("png_pipe", "jpeg_pipe", "webp_pipe", "bmp_pipe", "tiff_pipe", "image2")

data class ConvertInput(val id: String, val name: String, val size: Long?, val file: File?, val info: LocalMediaInfo,
    val selected: Boolean = info.kind != LocalMediaKind.Unsupported, val preset: String = info.defaultPreset,
    val advanced: Map<String, String> = emptyMap())

internal suspend fun inspectLocalMedia(installer: RuntimeInstaller, input: File, name: String): LocalMediaInfo {
    val runtime = installer.runtime()
    return runInterruptible {
        if (!runtime.ffprobe.canExecute()) throw WorkshopException("安装包的媒体探测工具无法运行，请重新安装。")
        val metadata = File.createTempFile("probe-", ".json", input.parentFile)
        try {
            val formats = simpleExtensions + imageDemuxers + listOf("mov", "matroska", "webm", "ogg", "mpegts", "mpeg", "asf")
            val process = ProcessBuilder(runtime.ffprobe.path, "-v", "error", "-protocol_whitelist", "file",
                "-format_whitelist", formats.joinToString(","), "-show_format", "-show_streams", "-of", "json", input.path)
                .directory(runtime.root).redirectOutput(metadata).redirectError(File("/dev/null")).apply {
                    environment().putAll(runtime.env)
                }.start()
            try {
                if (!process.waitFor(45, TimeUnit.SECONDS)) throw WorkshopException("检查这个文件超时，请重选或换一个文件。")
                if (process.exitValue() != 0 || metadata.length() !in 1..2_000_000) {
                    throw WorkshopException("读不出影音轨道。它可能是文档、压缩包，或文件已经损坏。")
                }
                val report = JSONObject(metadata.readText(Charsets.UTF_8))
                val container = report.optJSONObject("format")?.optString("format_name").orEmpty()
                val webm = "matroska" in container && DataInputStream(input.inputStream().buffered()).use { stream ->
                    val header = ByteArray(minOf(input.length(), 4096).toInt()).also { stream.readFully(it) }
                    (0 until header.size - 6).any { i ->
                        header[i] == 0x42.toByte() && header[i + 1] == 0x82.toByte() && header[i + 2] == 0x84.toByte()
                            && String(header, i + 3, 4, Charsets.US_ASCII) == "webm"
                    }
                }
                LocalMediaInfo.read(report, name, webm)
            } finally {
                if (process.isAlive) process.destroyForcibly()
            }
        } finally {
            metadata.delete()
        }
    }
}
