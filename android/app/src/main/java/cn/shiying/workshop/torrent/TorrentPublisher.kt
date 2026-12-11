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
import cn.shiying.workshop.data.PublishChildren
import cn.shiying.workshop.data.PublishDocument
import cn.shiying.workshop.data.PublishTree
import cn.shiying.workshop.data.publishChecksum
import cn.shiying.workshop.filenameExtension
import cn.shiying.workshop.isUuid
import cn.shiying.workshop.newId
import cn.shiying.workshop.publicDownloadPath
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import org.json.JSONObject
import java.io.File
import java.nio.file.Files
import java.nio.file.LinkOption.NOFOLLOW_LINKS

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
        val taskDir = disk.taskDir(taskId)
        val journal = AtomicFile(File(taskDir, "publish.json"))
        val documents = File(taskDir, "publish-documents.txt")
        val record = try {
            JSONObject(journal.openRead().use { String(it.readBounded(16 * 1024), Charsets.UTF_8) })
        } catch (_: java.io.FileNotFoundException) {
            return
        }
        val committed = repository.collections.value.any { it.id == taskId }
        if (!committed) {
            val tree = record.optString("tree")
            if (tree.isEmpty()) rollbackMedia(record.getString("folder"))
            else if (record.optInt("ownershipVersion") == 1) rollbackTree(record, Uri.parse(tree), documents)
        }
        journal.delete()
        documents.delete()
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
        val tree = PublishTree(resolver, Uri.parse(destination.path))
        val parent = checkNotNull(tree.parent(folderParts(destination.subfolder), create = true))
        val siblings = tree.children(parent)
        require(!siblings.containsName(label)) { "保存目录已有同名合集。" }
        val stageName = ".shiying-${newId()}"
        val record = JSONObject().put("tree", tree.tree.toString()).put("parent", parent.toString())
            .put("stageName", stageName).put("finalName", label).put("ownershipVersion", 1)
        val stage = tree.create(parent, siblings, Document.MIME_TYPE_DIR, stageName).uri
        record.put("stage", stage.toString())
        disk.write(journal, record.toString().toByteArray())
        val directories = mutableMapOf(emptyList<String>() to stage)
        val beforeRename = mutableMapOf<Uri, PublishChildren>()
        val filesByIndex = files.associateBy { it.fileIndex }
        val staged = File(journal.parentFile, "publish-documents.txt").bufferedWriter().use { owned ->
            fun create(directory: Uri, mime: String, name: String): Uri {
                val children = beforeRename.getOrPut(directory) { tree.children(directory) }
                val document = tree.create(directory, children, mime, name)
                owned.appendLine(document.ownershipKey(directory.toString()))
                return document.uri
            }
            files.map { file ->
                currentCoroutineContext().ensureActive()
                val path = publishParts(task, file)
                var directory = stage
                for (index in 1 until path.size) {
                    val prefix = path.take(index)
                    directory = directories.getOrPut(prefix) {
                        create(directory, Document.MIME_TYPE_DIR, prefix.last())
                    }
                }
                val mime = mime(path.last())
                val uri = create(directory, mime, path.last())
                asset(task, file, uri, mime, copyHash(source(payload, file), uri, file.sizeBytes))
            }
        }
        currentCoroutineContext().ensureActive()
        val atCommit = tree.children(parent)
        check(atCommit.owned(stage.toString(), stageName, directory = true) != null) { "暂存目录已变化。" }
        check(!atCommit.containsName(label)) { "保存目录已有同名合集。" }
        val final = requireNotNull(DocumentsContract.renameDocument(resolver, stage, label)) { "无法发布合集目录。" }
        check(final == stage || !atCommit.containsIdentity(final.toString())) { "系统文件夹返回了已存在的目录。" }
        record.put("final", final.toString())
        disk.write(journal, record.toString().toByteArray())
        check(tree.children(parent).owned(final.toString(), label, directory = true) != null) {
            "保存位置改写了合集名称。"
        }
        val finalChildren = mutableMapOf<Uri, PublishChildren>()
        val finalDirs = mutableMapOf(emptyList<String>() to final)
        val published = staged.map { asset ->
            currentCoroutineContext().ensureActive()
            val relative = publishParts(task, filesByIndex.getValue(asset.fileIndex))
            var directory = final
            for (index in 1 until relative.size) {
                val prefix = relative.take(index)
                directory = finalDirs.getOrPut(prefix) {
                    val children = finalChildren.getOrPut(directory) { tree.children(directory) }
                    relocatedDocument(tree.tree, children, stage, final, directories.getValue(prefix),
                        prefix.last(), directory = true).uri
                }
            }
            val children = finalChildren.getOrPut(directory) { tree.children(directory) }
            val current = relocatedDocument(tree.tree, children, stage, final, Uri.parse(asset.uri),
                relative.last(), directory = false)
            verifyHash(current.uri, asset.sizeBytes, asset.sha256)
            asset.copy(uri = current.identity)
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
        val sha = copyHash(file, target, expected)
        verifyHash(target, expected, sha)
        return sha
    }

    private suspend fun copyHash(file: File, target: Uri, expected: Long): String {
        val coroutine = currentCoroutineContext()
        val input = if (expected == 0L && !file.exists()) ByteArray(0).inputStream() else file.inputStream()
        return input.use { source ->
            requireNotNull(resolver.openOutputStream(target, "w")).use { sink ->
                publishChecksum(source, coroutine::ensureActive, expected) { buffer, size ->
                    sink.write(buffer, 0, size)
                }
            }
        }.second
    }

    private suspend fun verifyHash(target: Uri, expected: Long, sha: String) {
        val coroutine = currentCoroutineContext()
        val verified = requireNotNull(resolver.openInputStream(target)).use {
            publishChecksum(it, coroutine::ensureActive, expected)
        }
        check(verified.second == sha) { "文件写入后校验失败。" }
    }

    private fun relocatedDocument(tree: Uri, children: PublishChildren, stage: Uri, final: Uri,
        prior: Uri, name: String, directory: Boolean): PublishDocument {
        children.owned(prior.toString(), name, directory)?.let { return it }
        // ExternalStorageProvider derives document IDs from paths. Its directory rename rebases
        // descendant IDs under the returned root. Opaque IDs must continue to match exactly.
        val movedId = if (stage != final && tree.authority == "com.android.externalstorage.documents") {
            val oldRoot = DocumentsContract.getDocumentId(stage) + "/"
            DocumentsContract.getDocumentId(prior).takeIf { it.startsWith(oldRoot) }?.let {
                DocumentsContract.getDocumentId(final) + "/" + it.removePrefix(oldRoot)
            }
        } else null
        val moved = movedId?.let { DocumentsContract.buildDocumentUriUsingTree(tree, it).toString() }
        return checkNotNull(children.owned(moved, name, directory)) { "发布后无法验证文件或目录身份。" }
    }

    private fun rollbackTree(record: JSONObject, selectedTree: Uri, documents: File) {
        val tree = PublishTree(resolver, selectedTree)
        val parent = Uri.parse(record.getString("parent"))
        val siblings = tree.children(parent)
        val final = record.optString("final").takeIf(String::isNotEmpty)
        val ownedRoot = if (final != null) {
            siblings.owned(final, record.getString("finalName"), directory = true)
        } else {
            siblings.owned(record.optString("stage"), record.getString("stageName"), directory = true)
        } ?: return
        if (!tree.hasStableIdentity(ownedRoot.uri)) return
        val owned = mutableSetOf<String>()
        if (documents.isFile) documents.useLines { lines ->
            lines.filter { it.length == 64 }.forEach(owned::add)
        }
        fun deleteOwned(document: PublishDocument) {
            val uri = document.uri
            if (!tree.hasStableIdentity(uri)) return
            if (document.directory) {
                val children = tree.children(uri)
                children.journaled(document.identity, owned).forEach(::deleteOwned)
                // SAF providers may delete trees recursively, with no atomic empty-directory operation.
                return
            }
            check(DocumentsContract.deleteDocument(resolver, uri))
        }
        deleteOwned(ownedRoot)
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
