package cn.shiying.workshop.data

import android.content.ContentUris
import android.content.ContentValues
import android.content.Context
import android.net.Uri
import android.os.Environment
import android.provider.DocumentsContract
import android.provider.MediaStore
import android.provider.OpenableColumns
import cn.shiying.workshop.Diagnostic
import cn.shiying.workshop.DownloadDestination
import cn.shiying.workshop.folderSegments
import cn.shiying.workshop.publicDownloadPath
import cn.shiying.workshop.WorkshopException
import cn.shiying.workshop.newId
import cn.shiying.workshop.isUuid
import java.io.File
import java.io.FileNotFoundException
import java.io.IOException
import java.io.InputStream
import java.security.MessageDigest

class MediaPublisher(private val context: Context, private val repo: TaskRepository) {
    private val resolver = context.contentResolver
    private val inputs = File(context.noBackupFilesDir, "shiying_inputs")

    fun inputName(uri: Uri): String = resolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME),
        null, null, null)?.use { if (it.moveToFirst()) safeName(it.getString(0).orEmpty()) else null }
        ?.takeIf { it.isNotBlank() } ?: "本机文件"

    fun stage(uri: Uri, name: String, check: () -> Unit): File {
        val sizeHint = resolver.query(uri, arrayOf(OpenableColumns.SIZE),
            null, null, null)?.use {
            if (it.moveToFirst() && !it.isNull(0)) it.getLong(0) else 0L
        }
        val extension = name.substringAfterLast('.', "").takeIf { it.matches(Regex("[a-zA-Z0-9]{1,12}")) }.orEmpty()
        if (sizeHint != null && sizeHint > context.noBackupFilesDir.usableSpace) {
            throw WorkshopException("手机剩余空间不够，请腾出空间后再选。")
        }
        inputs.mkdirs()
        val id = newId()
        val file = File(inputs, if (extension.isEmpty()) id else "$id.$extension")
        try {
            val input = resolver.openInputStream(uri) ?: throw WorkshopException("系统没有给应用读取这个文件的权限。")
            val size = input.use { stream ->
                file.outputStream().use { output ->
                    val buffer = ByteArray(256 * 1024)
                    var total = 0L
                    while (true) {
                        check()
                        val read = stream.read(buffer)
                        if (read == -1) break
                        output.write(buffer, 0, read)
                        total += read
                    }
                    total
                }
            }
            if (size <= 0) throw WorkshopException("这个媒体文件是空的。")
            return file
        } catch (e: Exception) {
            file.delete()
            throw e
        }
    }

    fun discardInput(path: String?) {
        val file = path?.let(::File) ?: return
        if (file.parentFile == inputs && isUuid(file.name.substringBefore('.')) && file.canonicalFile == file) {
            file.delete()
        }
    }

    @Synchronized
    fun publish(owner: String, file: File, name: String, mime: String, size: Long, sha: String,
        duration: Long?, downloads: Boolean, check: () -> Unit = {},
        destination: DownloadDestination? = null, sourceUrl: String? = null): LocalAsset {
        var step = "检查待保存文件"
        try {
            check()
            if (!file.isFile || file.length() != size || (destination == null && size <= 0) || !sha.matches(Regex("[a-f0-9]{64}"))) {
                throw IntegrityException("临时成品的实际大小或预期摘要不正确。")
            }
            if (destination?.path?.startsWith("content://") == true) {
                step = "通过系统文件夹授权保存和回读校验"
                return publishTree(owner, file, name, mime, size, sha, destination, sourceUrl, check)
            }
            val volume = MediaStore.VOLUME_EXTERNAL_PRIMARY
            val (collection, directory) = when {
                destination != null || downloads -> MediaStore.Downloads.getContentUri(volume) to Environment.DIRECTORY_DOWNLOADS
                mime.startsWith("video/") -> MediaStore.Video.Media.getContentUri(volume) to Environment.DIRECTORY_MOVIES
                mime.startsWith("audio/") -> MediaStore.Audio.Media.getContentUri(volume) to Environment.DIRECTORY_MUSIC
                mime.startsWith("image/") -> MediaStore.Images.Media.getContentUri(volume) to Environment.DIRECTORY_PICTURES
                else -> throw IllegalArgumentException("MediaStore 不支持此媒体类型。")
            }
            val relative = if (destination == null) "$directory/拾影工坊/" else
                (listOf(publicDownloadPath(destination.path)) + folderSegments(destination.subfolder))
                    .joinToString("/") + "/"
            val stem = safeName(name.substringBeforeLast('.', name), 160).ifBlank { "成品" }
            val suffix = name.substringAfterLast('.', "").takeIf { it.matches(Regex("[a-zA-Z0-9]{1,12}")) }
            if (destination == null && suffix == null) throw IllegalArgumentException("成品扩展名无效。")
            val ownerTag = MessageDigest.getInstance("SHA-256").digest(owner.toByteArray(Charsets.UTF_8))
                .take(10).joinToString("") { "%02x".format(it) }
            val display = if (destination == null) "$stem-$ownerTag.$suffix"
                else safeFileName(name)
            val reservedName = if (destination == null) display else "shiying-pending-$ownerTag"

            step = "查询此前保存的 MediaStore 条目"
            val recorded = repo.asset(owner)
            val recordedUri = recorded?.let { Uri.parse(it.uri) }
            val status = recordedUri?.let { pendingStatus(it) }
            if (recorded != null && status == 0 && verify(recorded, check) == true) {
                return recorded.copy(name = actualName(checkNotNull(recordedUri)) ?: recorded.name, pending = false)
                    .also { if (recorded.pending) repo.recordAsset(it) }
            }

            step = "保留 MediaStore 保存位置"
            val pending = if (recorded?.pending == true && status == 1) recordedUri else null
            val found = runCatching { pending ?: findPending(collection, reservedName, relative) }
            val uri = found.getOrNull() ?: try {
                resolver.insert(collection, ContentValues().apply {
                    put(MediaStore.MediaColumns.DISPLAY_NAME, reservedName)
                    put(MediaStore.MediaColumns.MIME_TYPE, mime)
                    put(MediaStore.MediaColumns.RELATIVE_PATH, relative)
                    put(MediaStore.MediaColumns.IS_PENDING, 1)
                }) ?: throw IOException("MediaStore.insert 返回了空 URI。")
            } catch (e: Exception) {
                found.exceptionOrNull()?.let { e.addSuppressed(it) }
                throw e
            }
            val asset = LocalAsset(recorded?.id ?: newId(), owner, uri.toString(), display, mime, size, sha, duration, true,
                category = if (destination == null) "media" else "file", sourceUrl = sourceUrl,
                displayFolder = relative.trimEnd('/'))
            step = "记录待发布的成品"
            repo.recordAsset(asset)

            step = "打开 MediaStore 输出流"
            val preferred = runCatching { resolver.openOutputStream(uri, "wt") }
            val output = preferred.getOrNull() ?: try {
                resolver.openOutputStream(uri, "w") ?: throw IOException("MediaStore 返回了空输出流。")
            } catch (e: Exception) {
                preferred.exceptionOrNull()?.let { e.addSuppressed(it) }
                throw e
            }
            output.use { sink ->
                step = "写入并关闭 MediaStore 输出流"
                val written = file.inputStream().use { stream ->
                    checksum(stream, check) { buffer, count -> sink.write(buffer, 0, count) }
                }
                if (written != (size to sha)) throw IntegrityException("写入时文件大小或 SHA-256 不匹配。")
            }

            step = "回读待发布文件并校验 SHA-256"
            // Some providers do not allow reading a pending row. Verify it after clearing IS_PENDING.
            val verifiedPending = try {
                verify(asset, check)
            } catch (_: FileNotFoundException) {
                null
            }
            if (verifiedPending == false) throw IntegrityException("待发布文件回读的大小或 SHA-256 不匹配。")

            check()
            step = "提交 MediaStore 条目"
            if (resolver.update(uri, ContentValues().apply {
                    if (destination != null) put(MediaStore.MediaColumns.DISPLAY_NAME, display)
                    put(MediaStore.MediaColumns.IS_PENDING, 0)
                },
                    null, null) != 1) throw IOException("更新 IS_PENDING 时没有更新唯一一条记录。")

            if (verifiedPending == null) {
                step = "回读已发布文件并校验 SHA-256"
                when (verify(asset, check)) {
                    null -> throw IOException("MediaStore 返回了空输入流。")
                    false -> throw IntegrityException("已发布文件回读的大小或 SHA-256 不匹配。")
                    true -> Unit
                }
            }
            step = "记录保存完毕的成品"
            return asset.copy(name = actualName(uri) ?: display, pending = false).also { repo.recordAsset(it) }
        } catch (e: Exception) {
            check()
            val code = when (e) {
                is IntegrityException -> "DAMAGED"
                is IllegalArgumentException -> "CONTAINER"
                is android.database.sqlite.SQLiteException -> "ENGINE"
                else -> "PERMISSION"
            }
            val message = when (code) {
                "DAMAGED" -> "保存后的文件校验没通过，请重试。"
                "CONTAINER" -> "这个文件的类型或扩展名无法保存。"
                else -> "保存没完成，请查看排查详情后重试。"
            }
            val diagnostic = Diagnostic.fromFailure("publish", e, step)
            val trace = diagnostic.trace + e.suppressed.map { error ->
                Diagnostic.fromFailure("publish", error, step).rawSummary
            }
            throw WorkshopException(message, code, diagnostic.copy(trace = trace), e)
        }
    }

    private data class Document(val uri: Uri, val name: String, val mime: String)

    private fun children(tree: Uri, parent: Uri): List<Document> {
        val columns = arrayOf(DocumentsContract.Document.COLUMN_DOCUMENT_ID,
            DocumentsContract.Document.COLUMN_DISPLAY_NAME, DocumentsContract.Document.COLUMN_MIME_TYPE)
        val uri = DocumentsContract.buildChildDocumentsUriUsingTree(tree, DocumentsContract.getDocumentId(parent))
        return resolver.query(uri, columns, null, null, null)?.use { rows ->
            buildList {
                while (rows.moveToNext()) add(Document(
                    DocumentsContract.buildDocumentUriUsingTree(tree, rows.getString(0)),
                    rows.getString(1), rows.getString(2)))
            }
        } ?: throw IOException("无法列出文件夹中的文件。")
    }

    private fun safeFileName(name: String): String {
        val split = name.lastIndexOf('.')
        val suffix = if (split > 0) safeName(name.substring(split + 1), 48) else ""
        val stem = safeName(if (suffix.isEmpty()) name else name.substring(0, split), 130).ifBlank { "下载文件" }
        return if (suffix.isEmpty()) stem else "$stem.$suffix"
    }

    private fun publishTree(owner: String, file: File, name: String, mime: String, size: Long, sha: String,
        destination: DownloadDestination, sourceUrl: String?, check: () -> Unit): LocalAsset {
        val tree = Uri.parse(destination.path)
        if (!DocumentsContract.isTreeUri(tree) || resolver.persistedUriPermissions.none {
                it.uri == tree && it.isReadPermission && it.isWritePermission
            }) throw SecurityException("系统文件夹授权已失效。")
        var parent = DocumentsContract.buildDocumentUriUsingTree(tree, DocumentsContract.getTreeDocumentId(tree))
        for (segment in folderSegments(destination.subfolder)) {
            check()
            val folder = children(tree, parent).firstOrNull {
                it.name == segment && it.mime == DocumentsContract.Document.MIME_TYPE_DIR
            }
            parent = folder?.uri ?: DocumentsContract.createDocument(resolver, parent,
                DocumentsContract.Document.MIME_TYPE_DIR, segment) ?: throw IOException("无法创建子目录。")
            if (folder == null && actualName(parent) != segment) throw IOException("子目录与已有文件重名。")
        }
        val siblings = children(tree, parent)
        val old = repo.asset(owner)
        val stagingName = ".shiying-$owner.pending"
        val priorFinal = old?.let { prior -> siblings.firstOrNull { it.name == prior.name } }
        val hasStaged = siblings.any { it.name.startsWith(stagingName) }
        if (old != null && priorFinal != null && !hasStaged) {
            val recovered = old.copy(uri = priorFinal.uri.toString(), pending = false)
            if (verify(recovered, check) == true) return recovered.also(repo::recordAsset)
        }
        val staged = siblings.firstOrNull { it.name.startsWith(stagingName) }?.uri
            ?: DocumentsContract.createDocument(resolver, parent, mime, stagingName)
            ?: throw IOException("系统文件夹拒绝新建文件。")
        val clean = safeFileName(name)
        val ext = clean.lastIndexOf('.')
        val stem = if (ext > 0) clean.substring(0, ext) else clean
        val suffix = if (ext > 0) clean.substring(ext) else ""
        val existing = children(tree, parent).map { it.name.lowercase(java.util.Locale.ROOT) }.toSet()
        val finalName = generateSequence(1) { it + 1 }.map { i ->
            if (i == 1) clean else "$stem ($i)$suffix"
        }.first { it.lowercase(java.util.Locale.ROOT) !in existing }
        val asset = LocalAsset(old?.id ?: newId(), owner, staged.toString(), finalName, mime, size, sha,
            null, true, category = "file", sourceUrl = sourceUrl, displayFolder = destination.display,
            folderUri = parent.toString())
        repo.recordAsset(asset)
        val output = resolver.openOutputStream(staged, "wt") ?: throw IOException("无法打开目标文件输出流。")
        output.use { sink ->
            val written = file.inputStream().use { stream ->
                checksum(stream, check) { buffer, count -> sink.write(buffer, 0, count) }
            }
            if (written != (size to sha)) throw IntegrityException("写入时文件大小或 SHA-256 不匹配。")
        }
        if (verify(asset, check) != true) throw IntegrityException("文件回读校验失败。")
        check()
        val final = DocumentsContract.renameDocument(resolver, staged, finalName)
            ?: throw IOException("系统文件夹拒绝提交文件名。")
        return asset.copy(uri = final.toString(), name = actualName(final) ?: finalName, pending = false)
            .also(repo::recordAsset)
    }

    private class IntegrityException(message: String) : IOException(message)

    @Synchronized
    fun recover() {
        repo.pending().forEach { asset ->
            val uri = Uri.parse(asset.uri)
            val pending = runCatching { pendingStatus(uri) }.getOrNull()
            if (pending == 0 && runCatching { verify(asset) }.getOrNull() == true) {
                repo.recordAsset(asset.copy(name = actualName(uri) ?: asset.name, pending = false))
                repo.recoverPublished(asset.owner)
            }
        }
        repo.jobs.value.filter { it.state == "paused" }.forEach { job ->
            val owner = job.options.optString("owner").ifBlank { job.id }
            val asset = repo.asset(owner)
            if (asset != null && !asset.pending && runCatching { verify(asset) }.getOrNull() == true) {
                repo.recoverPublished(job.id)
            }
        }
    }

    @Suppress("DEPRECATION")
    private fun findPending(collection: Uri, name: String, path: String): Uri? =
        resolver.query(MediaStore.setIncludePending(collection), arrayOf(MediaStore.MediaColumns._ID),
            "display_name=? AND relative_path IN (?,?) AND is_pending=1 AND owner_package_name=?",
            arrayOf(name, path, path.trimEnd('/'), context.packageName), "_id DESC")?.use {
            if (it.moveToFirst()) ContentUris.withAppendedId(collection, it.getLong(0)) else null
        }

    private fun pendingStatus(uri: Uri): Int? =
        resolver.query(uri, arrayOf(MediaStore.MediaColumns.IS_PENDING), null, null, null)?.use {
            if (it.moveToFirst()) it.getInt(0) else null
        }

    private fun actualName(uri: Uri): String? =
        runCatching {
            resolver.query(uri, arrayOf(MediaStore.MediaColumns.DISPLAY_NAME), null, null, null)?.use {
                if (it.moveToFirst()) it.getString(0) else null
            }
        }.getOrNull()

    private fun verify(asset: LocalAsset, check: () -> Unit = {}): Boolean? =
        resolver.openInputStream(Uri.parse(asset.uri))?.use {
            checksum(it, check) == (asset.size to asset.sha256)
        }

    companion object {
        fun safeName(name: String, bytes: Int = 180): String {
            val result = StringBuilder()
            var used = 0
            var offset = 0
            while (offset < name.length) {
                val point = name.codePointAt(offset)
                offset += Character.charCount(point)
                val type = Character.getType(point)
                val replacement = Character.isISOControl(point) || type == Character.SURROGATE.toInt() ||
                    (type == Character.FORMAT.toInt() && point != 0x200d) ||
                    (point <= 127 && point.toChar() in "/\\:*?\"<>|#")
                val next = if (replacement) "_" else String(Character.toChars(point))
                used += next.toByteArray(Charsets.UTF_8).size
                if (used > bytes) break
                result.append(next)
            }
            return result.toString().replace(Regex("\\s+"), " ").trim('.', ' ', '_')
        }
        fun checksum(input: InputStream, check: () -> Unit = {},
            copy: (ByteArray, Int) -> Unit = { _, _ -> }): Pair<Long, String> {
            val digest = MessageDigest.getInstance("SHA-256")
            var size = 0L
            val buffer = ByteArray(256 * 1024)
            while (true) {
                check()
                val length = input.read(buffer)
                if (length < 0) break
                digest.update(buffer, 0, length)
                copy(buffer, length)
                size += length
            }
            return size to digest.digest().joinToString("") { "%02x".format(it) }
        }

        fun mime(extension: String, audioOnly: Boolean = false): String = when (extension.lowercase()) {
            "mp4", "m4v" -> if (audioOnly) "audio/mp4" else "video/mp4"
            "mkv" -> "video/x-matroska"
            "mka" -> "audio/x-matroska"
            "m4a" -> "audio/mp4"
            "mp3" -> "audio/mpeg"
            "aac" -> "audio/aac"
            "wav" -> "audio/wav"
            "flac" -> "audio/flac"
            "ogg" -> if (audioOnly) "audio/ogg" else "video/ogg"
            "opus" -> "audio/ogg"
            "aiff", "aif" -> "audio/x-aiff"
            "mov" -> if (audioOnly) "audio/quicktime" else "video/quicktime"
            "avi" -> "video/x-msvideo"
            "ts" -> "video/mp2t"
            "gif" -> "image/gif"
            "jpg", "jpeg" -> "image/jpeg"
            "png" -> "image/png"
            "webp" -> "image/webp"
            "webm" -> if (audioOnly) "audio/webm" else "video/webm"
            else -> throw WorkshopException("不知道这种文件该存到哪里。")
        }
    }
}
