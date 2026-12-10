package cn.shiying.workshop.torrent

import android.content.ContentProviderOperation
import android.content.ContentResolver
import android.content.ContentUris
import android.content.ContentValues
import android.content.Context
import android.net.Uri
import android.provider.DocumentsContract
import android.provider.DocumentsContract.Document
import android.provider.MediaStore
import android.util.AtomicFile
import android.webkit.MimeTypeMap
import cn.shiying.workshop.DEFAULT_FILE_FOLDER
import cn.shiying.workshop.DownloadDestination
import cn.shiying.workshop.filenameExtension
import cn.shiying.workshop.isUuid
import cn.shiying.workshop.newId
import cn.shiying.workshop.publicDownloadPath
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import org.json.JSONObject
import java.io.File
import java.io.InputStream
import java.io.OutputStream
import java.nio.file.Files
import java.nio.file.LinkOption.NOFOLLOW_LINKS
import java.security.MessageDigest

internal class TorrentDisk(context: Context) {
    private val baseDir = context.noBackupFilesDir
    private val root: File
        get() = File(baseDir.canonicalFile, "shiying_torrents").apply { mkdirs() }

    fun taskDir(id: String): File {
        require(isUuid(id))
        val parent = root.canonicalFile
        return File(parent, id).also { require(it.parentFile == parent && it.absoluteFile == it.canonicalFile) }
    }

    fun payload(id: String): File {
        val dir = taskDir(id)
        return File(dir, "payload").also { require(it.parentFile == dir && it.absoluteFile == it.canonicalFile) }
    }

    fun write(file: File, bytes: ByteArray) {
        check(file.parentFile?.let { it.isDirectory || it.mkdirs() } == true)
        val atomic = AtomicFile(file)
        val stream = atomic.startWrite()
        try {
            stream.write(bytes)
            atomic.finishWrite(stream)
        } catch (error: Throwable) {
            atomic.failWrite(stream)
            throw error
        }
    }

    fun cleanPayload(id: String) {
        clean(payload(id))
        AtomicFile(File(taskDir(id), "resume.bin")).delete()
    }

    fun cleanTask(id: String) = clean(taskDir(id))

    private fun clean(file: File) {
        if (!Files.isDirectory(file.toPath(), NOFOLLOW_LINKS)) return
        Files.walk(file.toPath()).use { paths ->
            paths.sorted(Comparator.reverseOrder()).forEach { Files.deleteIfExists(it) }
        }
    }

    fun journalTasks(): List<String> = root.listFiles().orEmpty().filter {
        isUuid(it.name) && File(it, "publish.json").isFile
    }.map { it.name }
}

internal class TorrentPublisher(
    context: Context,
    private val repository: TorrentRepository,
    private val disk: TorrentDisk,
) {
    private val resolver = context.contentResolver
    private val downloads = MediaStore.Downloads.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY)
    private val owner = context.packageName

    fun reconcile(taskId: String) {
        val journal = AtomicFile(File(disk.taskDir(taskId), "publish.json"))
        val record = try {
            JSONObject(journal.openRead().use { String(it.readBounded(16 * 1024), Charsets.UTF_8) })
        } catch (_: java.io.FileNotFoundException) {
            return
        }
        val committed = repository.collections.value.any { it.id == taskId }
        if (!committed) {
            val tree = record.optString("tree")
            if (tree.isEmpty()) rollbackMedia(record.getString("folder"))
            else rollbackTree(record, Uri.parse(tree))
        }
        journal.delete()
    }

    suspend fun publish(task: TorrentTask, manifest: List<TorrentFileEntry>,
        onCommit: suspend (TorrentCollection, List<TorrentAssetFile>) -> Unit) {
        require(task.policy.verified && task.policy.manifest) { "文件尚未验证，请重新下载。" }
        reconcile(task.id)
        val files = manifest.filter { it.selected && !it.isPad }
        check(files.isNotEmpty() && files.sumOf { it.sizeBytes } == task.selectedBytes)
        val payload = disk.payload(task.id)
        val destination = task.destination
        val title = task.title.take(70).trimEnd('.', ' ').ifBlank { "磁力下载" }
        val label = "$title (${task.id})"
        pathKey(label)
        folderParts(destination?.subfolder.orEmpty())
        val journal = File(disk.taskDir(task.id), "publish.json")
        try {
            val result = if (destination?.path?.startsWith("content://") == true) {
                publishTree(task, destination, payload, files, label, journal)
            } else {
                val base = publicDownloadPath(destination?.path?.takeIf(String::isNotBlank) ?: DEFAULT_FILE_FOLDER)
                val folder = (listOf(base) + folderParts(destination?.subfolder.orEmpty()) + label).joinToString("/")
                publishMedia(task, payload, files, folder, journal)
            }
            currentCoroutineContext().ensureActive()
            onCommit(result.first, result.second)
        } finally {
            // The committed database is the authority if the process stops after the provider commits.
            reconcile(task.id)
        }
    }

    private suspend fun publishMedia(task: TorrentTask, payload: File, files: List<TorrentFileEntry>,
        folder: String, journal: File): Pair<TorrentCollection, List<TorrentAssetFile>> {
        disk.write(journal, JSONObject().put("folder", folder).toString().toByteArray())
        val assets = files.map { file ->
            currentCoroutineContext().ensureActive()
            val relative = publishParts(task, file)
            val name = relative.last()
            val mime = mime(name)
            val path = (listOf(folder) + relative.dropLast(1)).joinToString("/")
            val uri = requireNotNull(resolver.insert(downloads, ContentValues().apply {
                put(MediaStore.MediaColumns.DISPLAY_NAME, name)
                put(MediaStore.MediaColumns.MIME_TYPE, mime)
                put(MediaStore.MediaColumns.RELATIVE_PATH, "$path/")
                put(MediaStore.MediaColumns.IS_PENDING, 1)
            })) { "无法创建公共下载文件。" }
            val sha = copyAndVerify(source(payload, file), uri, file.sizeBytes)
            asset(task, file, uri, mime, sha)
        }
        // Android's MediaProvider applies these updates as one batch. Set a bounded batch size for Binder.
        for (batch in assets.chunked(200)) {
            currentCoroutineContext().ensureActive()
            val operations = ArrayList(batch.map { asset ->
                ContentProviderOperation.newUpdate(Uri.parse(asset.uri))
                    .withValue(MediaStore.MediaColumns.IS_PENDING, 0)
                    .withExpectedCount(1).build()
            })
            resolver.applyBatch(MediaStore.AUTHORITY, operations)
        }
        return collection(task, folder, null, assets) to assets
    }

    private suspend fun publishTree(task: TorrentTask, destination: DownloadDestination, payload: File,
        files: List<TorrentFileEntry>, label: String, journal: File): Pair<TorrentCollection, List<TorrentAssetFile>> {
        val tree = Uri.parse(destination.path)
        require(DocumentsContract.isTreeUri(tree) && resolver.persistedUriPermissions.any {
            it.uri == tree && it.isReadPermission && it.isWritePermission
        }) { "保存目录的授权已失效，请重新选择目录。" }
        val root = DocumentsContract.buildDocumentUriUsingTree(tree, DocumentsContract.getTreeDocumentId(tree))
        val parent = folderParts(destination.subfolder).fold(root) { directory, name ->
            child(tree, directory, name, directory = true) ?: create(directory, Document.MIME_TYPE_DIR, name)
        }
        val stageName = ".shiying-${task.id}"
        val record = JSONObject().put("tree", tree.toString()).put("parent", parent.toString())
            .put("stageName", stageName).put("finalName", label)
        require(child(tree, parent, label, directory = true) == null && child(tree, parent, stageName, directory = true) == null) {
            "保存目录已有同名合集。"
        }
        disk.write(journal, record.toString().toByteArray())
        val stage = create(parent, Document.MIME_TYPE_DIR, stageName)
        record.put("stage", stage.toString())
        disk.write(journal, record.toString().toByteArray())
        require(displayName(stage) == stageName) { "保存位置不支持发布暂存目录。" }
        val directories = mutableMapOf(emptyList<String>() to stage)
        val staged = files.map { file ->
            currentCoroutineContext().ensureActive()
            val path = publishParts(task, file)
            var directory = stage
            for (index in 1 until path.size) {
                val prefix = path.take(index)
                directory = directories.getOrPut(prefix) {
                    create(directory, Document.MIME_TYPE_DIR, prefix.last()).also {
                        require(displayName(it) == prefix.last()) { "保存位置改写了目录名称。" }
                    }
                }
            }
            val mime = mime(path.last())
            val uri = create(directory, mime, path.last())
            val actualName = displayName(uri)
            require(actualName == path.last()) { "保存位置改写了文件名称。" }
            asset(task, file, uri, mime, copyAndVerify(source(payload, file), uri, file.sizeBytes))
        }
        currentCoroutineContext().ensureActive()
        val final = requireNotNull(DocumentsContract.renameDocument(resolver, stage, label)) { "无法发布合集目录。" }
        record.put("final", final.toString())
        disk.write(journal, record.toString().toByteArray())
        require(displayName(final) == label) { "保存位置改写了合集名称。" }
        val published = staged.map { asset ->
            val entry = files.first { it.fileIndex == asset.fileIndex }
            val relative = publishParts(task, entry)
            val directory = relative.dropLast(1).fold(final) { base, name ->
                checkNotNull(child(tree, base, name, directory = true))
            }
            val current = checkNotNull(child(tree, directory, relative.last(), directory = false))
            asset.copy(uri = current.toString())
        }
        val display = (listOf(destination.display) + folderParts(destination.subfolder) + label).joinToString("/")
        return collection(task, display, final.toString(), published) to published
    }

    private fun publishParts(task: TorrentTask, entry: TorrentFileEntry): List<String> {
        val parts = entry.relPath.split('/')
        parts.forEach(::pathKey)
        return if (task.isMultiFile && parts.size > 1) parts.drop(1) else parts
    }

    private fun source(payload: File, file: TorrentFileEntry): File {
        val location = File(payload, file.relPath)
        require(location.absoluteFile == location.canonicalFile && location.toPath().startsWith(payload.toPath()) &&
            (file.sizeBytes == 0L && !location.exists() || Files.isRegularFile(location.toPath(), NOFOLLOW_LINKS) &&
                location.length() == file.sizeBytes)) { "暂存文件缺失或长度不一致。" }
        return location
    }

    private suspend fun copyAndVerify(file: File, target: Uri, expected: Long): String {
        val input = if (expected == 0L && !file.exists()) ByteArray(0).inputStream() else file.inputStream()
        val written = input.use { source ->
            requireNotNull(resolver.openOutputStream(target, "w")).use { digest(source, it, expected) }
        }
        val verified = requireNotNull(resolver.openInputStream(target)).use { digest(it, null, expected) }
        check(written == verified) { "文件写入后校验失败。" }
        return verified
    }

    private suspend fun digest(input: InputStream, sink: OutputStream?, expected: Long): String {
        val digest = MessageDigest.getInstance("SHA-256")
        val buffer = ByteArray(128 * 1024)
        var count = 0L
        while (true) {
            currentCoroutineContext().ensureActive()
            val read = input.read(buffer)
            if (read < 0) break
            check(read <= expected - count) { "文件长度与清单不一致。" }
            sink?.write(buffer, 0, read)
            digest.update(buffer, 0, read)
            count += read
        }
        check(count == expected) { "文件长度与清单不一致。" }
        return digest.digest().hex()
    }

    private fun child(tree: Uri, parent: Uri, name: String, directory: Boolean): Uri? {
        val id = DocumentsContract.getDocumentId(parent)
        val children = DocumentsContract.buildChildDocumentsUriUsingTree(tree, id)
        val projection = arrayOf(Document.COLUMN_DOCUMENT_ID, Document.COLUMN_DISPLAY_NAME, Document.COLUMN_MIME_TYPE)
        return checkNotNull(resolver.query(children, projection, null, null, null)).use { cursor ->
            while (cursor.moveToNext()) {
                if (cursor.getString(1) == name && (cursor.getString(2) == Document.MIME_TYPE_DIR) == directory) {
                    return@use DocumentsContract.buildDocumentUriUsingTree(tree, cursor.getString(0))
                }
            }
            null
        }
    }

    private fun create(parent: Uri, mime: String, name: String): Uri =
        requireNotNull(DocumentsContract.createDocument(resolver, parent, mime, name)) { "保存位置无法创建文件或目录。" }

    private fun displayName(uri: Uri): String =
        checkNotNull(resolver.query(uri, arrayOf(Document.COLUMN_DISPLAY_NAME), null, null, null)).use {
            check(it.moveToFirst())
            it.getString(0)
        }

    private fun rollbackTree(record: JSONObject, tree: Uri) {
        val parent = Uri.parse(record.getString("parent"))
        val names = listOf(record.getString("finalName"), record.getString("stageName"))
        val found = names.mapNotNull { child(tree, parent, it, directory = true) }
        val saved = listOf("final", "stage").mapNotNull { key ->
            record.optString(key).takeIf(String::isNotEmpty)?.let(Uri::parse)
        }
        for (uri in (found + saved).distinct()) {
            try {
                check(DocumentsContract.deleteDocument(resolver, uri))
            } catch (_: java.io.FileNotFoundException) {
                // A successful directory rename may have invalidated its old document ID.
            }
        }
    }

    private fun rollbackMedia(folder: String) {
        val escape = folder.replace("!", "!!").replace("%", "!%").replace("_", "!_")
        val uri = MediaStore.setIncludePending(downloads)
        val selection = "${MediaStore.MediaColumns.RELATIVE_PATH} LIKE ? ESCAPE '!' AND ${MediaStore.MediaColumns.OWNER_PACKAGE_NAME}=?"
        val ids = checkNotNull(resolver.query(uri, arrayOf(MediaStore.MediaColumns._ID), selection,
            arrayOf("$escape/%", owner), null)).use { c ->
            buildList { while (c.moveToNext()) add(c.getLong(0)) }
        }
        for (id in ids) resolver.delete(ContentUris.withAppendedId(downloads, id), null, null)
    }

    private fun folderParts(raw: String): List<String> =
        if (raw.isBlank()) emptyList() else raw.split('/').onEach(::pathKey)

    private fun mime(name: String): String = MimeTypeMap.getSingleton().getMimeTypeFromExtension(filenameExtension(name))
        ?: "application/octet-stream"

    private fun asset(task: TorrentTask, file: TorrentFileEntry, uri: Uri, mime: String, sha: String) =
        TorrentAssetFile(newId(), task.id, file.fileIndex, file.relPath, uri.toString(), mime, file.sizeBytes, sha)

    private fun collection(task: TorrentTask, display: String, uri: String?, files: List<TorrentAssetFile>) =
        TorrentCollection(task.id, task.id, task.title, display, uri, files.size, task.selectedBytes)
}
