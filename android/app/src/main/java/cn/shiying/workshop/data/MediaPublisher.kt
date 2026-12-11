package cn.shiying.workshop.data

import android.content.ContentUris
import android.content.ContentValues
import android.content.Context
import android.net.Uri
import android.os.Environment
import android.provider.DocumentsContract
import android.provider.MediaStore
import android.provider.OpenableColumns
import android.util.Log
import android.webkit.MimeTypeMap
import cn.shiying.workshop.Diagnostic
import cn.shiying.workshop.DownloadDestination
import cn.shiying.workshop.folderSegments
import cn.shiying.workshop.publicDownloadPath
import cn.shiying.workshop.WorkshopException
import cn.shiying.workshop.newId
import cn.shiying.workshop.isUuid
import cn.shiying.workshop.text
import java.io.File
import java.io.FileNotFoundException
import java.io.IOException
import java.io.InputStream
import java.nio.file.Files
import java.nio.file.LinkOption
import java.security.MessageDigest

private val privateInputExtension = Regex("[a-zA-Z0-9]{1,12}")
private val reservedFilenameStem = Regex("(?:CON|PRN|AUX|NUL|(?:COM|LPT)[0-9¹²³]|CONIN[$]|CONOUT[$])",
    RegexOption.IGNORE_CASE)

internal fun referencedConversionInputs(jobs: List<LocalJob>): Set<File> = jobs.asSequence()
    .filter { it.kind == "local" && it.state != "completed" }
    .mapNotNull { it.options.text("input") }
    .map { File(it).canonicalFile }
    .toSet()

internal fun isUnreferencedPrivateInput(root: File, file: File, referenced: Set<File>): Boolean =
    file.parentFile == root && file !in referenced && isUuid(file.nameWithoutExtension) &&
        (file.extension.isEmpty() && file.name == file.nameWithoutExtension ||
            privateInputExtension.matches(file.extension)) &&
        root.canonicalFile == root && file.canonicalFile == file &&
        Files.isRegularFile(file.toPath(), LinkOption.NOFOLLOW_LINKS)

class MediaPublisher(private val context: Context, private val repo: TaskRepository) {
    private val resolver = context.contentResolver
    private val inputs = File(context.noBackupFilesDir.canonicalFile, "shiying_inputs")

    fun inputName(uri: Uri): String = resolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME),
        null, null, null)?.use { if (it.moveToFirst()) safeName(it.getString(0).orEmpty()) else null }
        ?.takeIf { it.isNotBlank() } ?: "本机文件"

    fun stage(uri: Uri, name: String, check: () -> Unit): File {
        val sizeHint = resolver.query(uri, arrayOf(OpenableColumns.SIZE),
            null, null, null)?.use {
            if (it.moveToFirst() && !it.isNull(0)) it.getLong(0) else 0L
        }
        val extension = name.substringAfterLast('.', "").takeIf(privateInputExtension::matches).orEmpty()
        if (sizeHint != null && sizeHint > context.noBackupFilesDir.usableSpace) {
            throw WorkshopException("手机剩余空间不够，请腾出空间后再选。")
        }
        inputs.mkdirs()
        if (!inputs.isDirectory || inputs.canonicalFile != inputs) throw IOException("无法使用私有转换目录。")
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
        runCatching { cleanupInput(file, referencedConversionInputs(repo.jobs.value)) }
            .onFailure { Log.w("MediaPublisher", "转换任务引用未能核对", it) }
    }

    private fun cleanupInput(file: File, referenced: Set<File>) {
        runCatching {
            if (isUnreferencedPrivateInput(inputs, file, referenced)) Files.deleteIfExists(file.toPath())
        }.onFailure { Log.w("MediaPublisher", "私有转换副本未清理", it) }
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
            val relative = if (destination == null) "$directory/直存/" else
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

    private fun stagedTreeDocument(siblings: PublishChildren, asset: LocalAsset): PublishDocument? =
        asset.treeStageName?.takeIf { asset.pending }?.let { siblings.owned(asset.uri, it, directory = false) }

    private fun availableTreeName(clean: String, siblings: PublishChildren): String {
        val ext = clean.lastIndexOf('.')
        val stem = if (ext > 0) clean.substring(0, ext) else clean
        val suffix = if (ext > 0) clean.substring(ext) else ""
        return generateSequence(1) { it + 1 }.map { i ->
            if (i == 1) clean else "$stem ($i)$suffix"
        }.first { !siblings.containsName(it) }
    }

    private fun verifiedTreeFinal(asset: LocalAsset, siblings: PublishChildren, check: () -> Unit = {}): LocalAsset? {
        if (asset.pending && asset.treeStageName == null) return null
        siblings.owned(asset.uri, asset.name, directory = false) ?: return null
        val recovered = asset.copy(pending = false, treeStageName = null)
        return recovered.takeIf { verify(it, check) == true }
    }

    private fun commitTree(tree: PublishTree, parent: Uri, asset: LocalAsset, clean: String,
        check: () -> Unit = {}): LocalAsset {
        check()
        val siblings = tree.children(parent)
        val staged = stagedTreeDocument(siblings, asset)
            ?: throw IOException("系统文件夹中的临时文件已变化。")
        val finalName = if (siblings.containsName(asset.name))
            availableTreeName(clean, siblings) else asset.name
        if (finalName != asset.name) repo.recordAsset(asset.copy(name = finalName))
        val final = DocumentsContract.renameDocument(resolver, staged.uri, finalName)
            ?: throw IOException("系统文件夹拒绝提交文件名。")
        check(final == staged.uri || !siblings.containsIdentity(final.toString())) { "系统文件夹返回了已存在的文件。" }
        val committed = asset.copy(uri = final.toString(), name = actualName(final) ?: finalName, pending = false,
            treeStageName = null)
        if (final != staged.uri && verify(committed, check) != true) {
            throw IntegrityException("发布后的文件回读校验失败。")
        }
        return committed
    }

    private fun deleteTreeStage(tree: PublishTree, parent: Uri, asset: LocalAsset) {
        val saved = repo.asset(asset.owner)?.takeIf {
            it.pending && it.uri == asset.uri && it.folderUri == parent.toString() &&
                it.treeStageName == asset.treeStageName
        } ?: return
        // If rename succeeded before a provider error, preserve the output at its new name.
        val staged = stagedTreeDocument(tree.children(parent), saved) ?: return
        // Path-based providers can give a replacement file the same document ID.
        if (!tree.hasStableIdentity(staged.uri)) return
        if (!DocumentsContract.deleteDocument(resolver, staged.uri)) throw IOException("无法清理未发布的临时文件。")
        repo.forgetAsset(saved.owner)
    }

    private fun publishTree(owner: String, file: File, name: String, mime: String, size: Long, sha: String,
        destination: DownloadDestination, sourceUrl: String?, check: () -> Unit): LocalAsset {
        val tree = PublishTree(resolver, Uri.parse(destination.path))
        val parent = checkNotNull(tree.parent(folderSegments(destination.subfolder), create = true, check = check))
        val siblings = tree.children(parent)
        val old = repo.asset(owner)?.takeIf { it.folderUri == parent.toString() }
        if (old != null && (!old.pending || tree.hasStableIdentity(Uri.parse(old.uri)))) {
            verifiedTreeFinal(old, siblings, check)?.let { return it.also(repo::recordAsset) }
            if (old.size == size && old.sha256 == sha &&
                stagedTreeDocument(siblings, old) != null && verify(old, check) == true) {
                return commitTree(tree, parent, old, safeFileName(name), check).also(repo::recordAsset)
            }
        }
        val clean = safeFileName(name)
        val finalName = availableTreeName(clean, siblings)
        val staged = run {
            val extension = MimeTypeMap.getSingleton().getExtensionFromMimeType(mime)
                ?.takeIf(privateInputExtension::matches)?.let { ".$it" }.orEmpty()
            tree.create(parent, siblings, mime, ".shiying-${newId()}.pending$extension")
        }
        val asset = LocalAsset(old?.id ?: newId(), owner, staged.identity, finalName, mime, size, sha,
            null, true, category = "file", sourceUrl = sourceUrl, displayFolder = destination.display,
            folderUri = parent.toString(), treeStageName = staged.name)
        val committed = try {
            repo.recordAsset(asset)
            if (stagedTreeDocument(tree.children(parent), asset) == null) throw IOException("系统文件夹中的临时文件已变化。")
            val output = resolver.openOutputStream(staged.uri, "wt") ?: throw IOException("无法打开目标文件输出流。")
            output.use { sink ->
                val written = file.inputStream().use { stream ->
                    checksum(stream, check) { buffer, count -> sink.write(buffer, 0, count) }
                }
                if (written != (size to sha)) throw IntegrityException("写入时文件大小或 SHA-256 不匹配。")
            }
            if (verify(asset, check) != true) throw IntegrityException("文件回读校验失败。")
            commitTree(tree, parent, asset, clean, check)
        } catch (e: Exception) {
            runCatching { deleteTreeStage(tree, parent, asset) }.onFailure(e::addSuppressed)
            throw e
        }
        return committed.also(repo::recordAsset)
    }

    private class IntegrityException(message: String) : IOException(message)

    private fun recoverTree(job: LocalJob, destination: DownloadDestination, asset: LocalAsset) {
        if (asset.treeStageName == null) return
        val tree = PublishTree(resolver, Uri.parse(destination.path))
        if (!tree.hasStableIdentity(Uri.parse(asset.uri))) return
        val parent = tree.parent(folderSegments(destination.subfolder), create = false) ?: return
        if (asset.folderUri != parent.toString()) return

        val siblings = tree.children(parent)
        val staged = stagedTreeDocument(siblings, asset)
        val canComplete = job.state in setOf("paused", "queued")
        if (staged == null) {
            val final = if (canComplete) verifiedTreeFinal(asset, siblings) else null
            if (final != null) {
                repo.recordAsset(final)
                repo.recoverPublished(job.id)
            } else if (!siblings.containsIdentity(asset.uri)) {
                repo.forgetAsset(asset.owner)
            }
            return
        }
        if (canComplete) {
            val intact = verify(asset) ?: throw IOException("无法回读系统文件夹中的临时文件。")
            if (intact) {
                val committed = try {
                    commitTree(tree, parent, asset, asset.name)
                } catch (e: Exception) {
                    runCatching { deleteTreeStage(tree, parent, asset) }.onFailure(e::addSuppressed)
                    throw e
                }
                repo.recordAsset(committed)
                repo.recoverPublished(job.id)
                return
            }
        }
        // There is no verified staged output to commit. The paused task can retry from private work data.
        deleteTreeStage(tree, parent, asset)
    }

    @Synchronized
    fun recover() {
        repo.pending().filter { it.folderUri == null }.forEach { asset ->
            runCatching {
                val uri = Uri.parse(asset.uri)
                if (pendingStatus(uri) == 0 && verify(asset) == true) {
                    repo.recordAsset(asset.copy(name = actualName(uri) ?: asset.name, pending = false))
                    repo.recoverPublished(asset.owner)
                }
            }.onFailure { Log.w("MediaPublisher", "MediaStore 发布恢复未完成", it) }
        }
        repo.jobs.value.filter { it.state != "completed" }.forEach { job ->
            runCatching {
                val owner = job.options.text("owner") ?: job.id
                val asset = repo.asset(owner)
                if (asset?.pending == false) {
                    if (job.state == "paused" && verify(asset) == true) repo.recoverPublished(job.id)
                } else if (asset != null) {
                    val destination = job.options.optJSONObject("fileDestination")?.let(DownloadDestination::fromJson)
                    if (destination?.path?.startsWith("content://") == true) {
                        recoverTree(job, destination, asset)
                    }
                }
            }.onFailure { Log.w("MediaPublisher", "任务发布恢复未完成", it) }
        }
        val referenced = referencedConversionInputs(repo.jobs.value)
        if (inputs.canonicalFile == inputs) inputs.listFiles()?.forEach { cleanupInput(it, referenced) }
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
        internal fun safeFileName(name: String): String {
            val split = name.lastIndexOf('.')
            val suffix = if (split > 0) safeName(name.substring(split + 1), 48) else ""
            val rawStem = if (suffix.isEmpty()) name else name.substring(0, split)
            val cleanStem = safeName(rawStem, 130).ifBlank { "下载文件" }
            val stem = if (reservedFilenameStem.matches(cleanStem.substringBefore('.').trimEnd())) {
                "file-" + safeName(rawStem, 125)
            } else cleanStem
            return if (suffix.isEmpty()) stem else "$stem.$suffix"
        }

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
            copy: (ByteArray, Int) -> Unit = { _, _ -> }): Pair<Long, String> =
            publishChecksum(input, check, copy = copy)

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
