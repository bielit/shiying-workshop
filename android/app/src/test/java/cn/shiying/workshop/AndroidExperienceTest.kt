package cn.shiying.workshop

import cn.shiying.workshop.data.LocalAsset
import cn.shiying.workshop.data.MediaPublisher
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class AndroidExperienceTest {
    @Test fun selectedTrackMetadataSurvivesHistoryJsonAndUpdatesTheMuxerEstimate() {
        val details = JSONObject("""
            {
              "defaultVideo":"h264", "defaultAudio":"aac", "sourceExt":"mp4",
              "qualities":[
                {"id":"h264", "ext":"mp4", "vcodec":"avc1.640029", "acodec":"none"},
                {"id":"vp9", "ext":"webm", "vcodec":"vp09.00.51.08", "acodec":"none"}
              ],
              "audioTracks":[
                {"id":"aac", "ext":"m4a", "acodec":"mp4a.40.2"},
                {"id":"opus", "ext":"webm", "acodec":"opus"}
              ]
            }
        """.trimIndent())
        val row = PreviewMedia(newId(), "短片", details = JSONObject(details.toString()))
        val original = row.originalFormat(TrackChoice(row.videoId, row.audioId))
        assertEquals("mp4", row.sourceExt)
        assertEquals(".mp4 · H.264 / AAC", original.sourceLabel)
        assertEquals("m4a", original.audioExtension)
        assertEquals("mp4", original.outputExtension)
        assertEquals("mkv", row.originalFormat(TrackChoice("vp9", "aac")).outputExtension)
        assertEquals("mkv", row.originalFormat(TrackChoice("h264", "opus")).outputExtension)
        val webm = row.originalFormat(TrackChoice("vp9", "opus"))
        assertEquals(".webm · VP9 / Opus", webm.sourceLabel)
        assertEquals("webm", webm.outputExtension)
        assertEquals("m4a", row.originalFormat(TrackChoice(null, "aac")).outputExtension)
    }

    @Test fun embeddedAudioAndLegacyMetadataDoNotInventMissingCodecsOrExtensions() {
        val row = PreviewMedia("one", "视频", details = JSONObject("""
            {"sourceExt":"mp4","defaultVideo":"a","defaultAudio":"a",
             "qualities":[{"id":"a","vcodec":"avc1","acodec":"mp4a.40.2"},{"id":"b"}],
             "audioTracks":[{"id":"a"}]}
        """.trimIndent()))
        val embedded = row.originalFormat(TrackChoice("a", "a"))
        assertFalse(embedded.separate)
        assertEquals(".mp4 · H.264 / AAC", embedded.sourceLabel)
        assertEquals("mp4", embedded.outputExtension)
        assertNull(row.originalFormat(TrackChoice("b", "a")).extension)
        val legacy = PreviewMedia("two", "旧记录", details = JSONObject("""
            {"defaultVideo":"a","qualities":[{"id":"a","height":720}]}
        """.trimIndent())).originalFormat(TrackChoice("a", null))
        assertEquals("原后缀未知 · 编码未知", legacy.sourceLabel)
        assertNull(legacy.outputExtension)
    }

    @Test fun queueSeparatesWebAndDirectProbesFromDownloadAndConversion() {
        val kinds = listOf("url", "file", "local", "transfer", "probe_url", "probe_file")
        assertEquals(kinds.take(4), kinds.filter { QueueSection.forKind(it) == QueueSection.Downloads })
        assertEquals(kinds.takeLast(2), kinds.filter { QueueSection.forKind(it) == QueueSection.Parses })
        assertEquals(QueueSection.Downloads, QueueSection.entries.first())
    }

    @Test fun searchMatchesTitleSavedFilenameAndLinkAcrossKeywords() {
        val fields = arrayOf("冬日短片", "Clip.MP4", "https://media.example/archives?token=abc")
        assertTrue(matchesSearch("  短片   mp4 archives ", *fields))
        assertTrue(matchesSearch("TOKEN=ABC", *fields))
        assertFalse(matchesSearch("短片 wav", *fields))
        assertTrue(matchesSearch(" "))
        assertEquals("https://media.example/archives", redactSearchLink(fields.last()))
    }

    @Test fun allFiveSortOrdersUseSavedTimeBytesOrName() {
        fun asset(id: String, name: String, size: Long, created: Long) =
            LocalAsset(id, id, "content://test/$id", name, "video/mp4", size, "", null, false, created)
        val rows = listOf(asset("a", "Zebra.mp4", 20, 10), asset("b", "alpha.mp4", 50, 20), asset("c", "beta.mp4", 10, 30))
        fun order(sort: LibrarySort) = sort.apply(rows).map { it.id }
        assertEquals(listOf("c", "b", "a"), order(LibrarySort.Newest))
        assertEquals(listOf("a", "b", "c"), order(LibrarySort.Oldest))
        assertEquals(listOf("b", "a", "c"), order(LibrarySort.Largest))
        assertEquals(listOf("c", "a", "b"), order(LibrarySort.Smallest))
        assertEquals(listOf("b", "c", "a"), order(LibrarySort.Name))
    }

    @Test fun videoIsDetectedFromTracksEvenWithAMisleadingName() {
        val info = inspect("mov,mp4,m4a", "录屏.txt", """
            {"codec_type":"video","codec_name":"h264","width":1920,"height":1080},
            {"codec_type":"audio","codec_name":"aac","channels":2}
        """)
        assertEquals(LocalMediaKind.Video, info.kind)
        assertEquals(".mp4 · H.264 / AAC", info.format?.sourceLabel)
        assertEquals("1920 × 1080", info.resolution)
        assertEquals(2550L, info.duration)
        assertTrue(presets.all(info::allows))
    }

    @Test fun silentVideoDisallowsPureAudioOutputs() {
        val info = inspect("matroska,webm", "无声.mkv",
            """{"codec_type":"video","codec_name":"vp9","width":640,"height":360}""", webm = true)
        assertEquals(LocalMediaKind.Video, info.kind)
        assertEquals("webm", info.format?.extension)
        assertEquals(listOf("mp4_hd", "mp4_chat", "gif_clip", "source_copy"), presets.filter(info::allows))
    }

    @Test fun audioWithCoverArtOnlyAllowsAudioTargetsAndCanBePublished() {
        val cover = """{"codec_type":"video","codec_name":"mjpeg","width":500,"height":500,"disposition":{"attached_pic":1}}"""
        for ((container, codec, ext) in listOf(
            Triple("wav", "pcm_s16le", "wav"), Triple("flac", "flac", "flac"), Triple("mp3", "mp3", "mp3"),
            Triple("mov,mp4,m4a", "aac", "m4a"), Triple("aac", "aac", "aac"),
            Triple("ogg", "vorbis", "ogg"), Triple("ogg", "opus", "opus")
        )) {
            val audio = """{"codec_type":"audio","codec_name":"$codec","channels":2}"""
            val info = inspect(container, "录音.$ext", "$cover,$audio")
            assertEquals(LocalMediaKind.Audio, info.kind)
            assertEquals(ext, info.format?.extension)
            assertEquals(ext, info.format?.outputExtension)
            assertEquals(listOf("audio_mp3", "audio_m4a", "source_copy"), presets.filter(info::allows))
            assertTrue(MediaPublisher.mime(ext, audioOnly = true).startsWith("audio/"))
        }
        assertEquals("audio/webm", MediaPublisher.mime("webm", audioOnly = true))
        assertEquals("video/webm", MediaPublisher.mime("webm"))
    }

    @Test fun staticImagesAndFilesWithoutReadableTracksAreUnselectedAndCannotEnqueue() {
        val still = """{"codec_type":"video","codec_name":"png","width":300,"height":200}"""
        val unsupported = listOf(inspect("png_pipe", "伪装.mp4", still),
            inspect("gif", "单帧.gif", """{"codec_type":"video","codec_name":"gif","width":50,"height":50,"nb_frames":"1"}"""),
            inspect("zip", "压缩包.zip", ""), inspect("", "损坏.mp4", ""))
        for (info in unsupported) {
            assertEquals(LocalMediaKind.Unsupported, info.kind)
            assertFalse(info.reason.isNullOrBlank())
            assertFalse(ConvertInput(newId(), "文件", null, null, info).selected)
            assertTrue(presets.none(info::allows))
        }
    }

    private val presets = listOf("mp4_hd", "mp4_chat", "audio_mp3", "audio_m4a", "gif_clip", "source_copy")

    private fun inspect(container: String, name: String, streams: String, webm: Boolean = false) =
        LocalMediaInfo.read(JSONObject("""
            {"format":{"format_name":"$container","duration":"2.55"},"streams":[$streams]}
        """.trimIndent()), name, webm)
}
