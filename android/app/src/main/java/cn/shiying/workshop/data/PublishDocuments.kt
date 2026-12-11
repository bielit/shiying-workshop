package cn.shiying.workshop.data

import android.content.ContentResolver
import android.net.Uri
import android.provider.DocumentsContract
import android.provider.DocumentsContract.Document
import java.io.IOException
import java.io.InputStream
import java.security.MessageDigest
import java.util.Locale

private const val HEX_DIGITS = "0123456789abcdef"

internal fun hasStablePublishId(authority: String?, documentId: String): Boolean =
    authority != "com.android.externalstorage.documents" && documentId.isNotEmpty() &&
        !documentId.startsWith('/') && !documentId.contains(":/")

private fun ByteArray.publishHex(): String = buildString(size * 2) {
    for (byte in this@publishHex) {
        val value = byte.toInt() and 0xff
        append(HEX_DIGITS[value shr 4])
        append(HEX_DIGITS[value and 15])
    }
}

internal data class PublishDocument(val identity: String, val name: String, val directory: Boolean) {
    val uri: Uri get() = Uri.parse(identity)

    fun ownershipKey(parent: String): String = MessageDigest.getInstance("SHA-256").digest(
        "$parent\u0000$identity\u0000$directory\u0000$name".toByteArray(Charsets.UTF_8)
    ).publishHex()
}

internal class PublishChildren(documents: List<PublishDocument>) {
    private val byIdentity = documents.associateByTo(mutableMapOf()) { it.identity }
    private val byName = documents.groupByTo(mutableMapOf()) { nameKey(it.name) }

    fun containsIdentity(identity: String): Boolean = identity in byIdentity
    fun containsName(name: String): Boolean = nameKey(name) in byName

    fun owned(identity: String?, name: String, directory: Boolean): PublishDocument? =
        identity?.let(byIdentity::get)?.takeIf { it.name == name && it.directory == directory }

    fun journaled(parent: String, identities: Set<String>): List<PublishDocument> =
        byIdentity.values.filter { it.ownershipKey(parent) in identities }

    fun uniqueNamed(name: String, directory: Boolean): PublishDocument? =
        byName[nameKey(name)]?.singleOrNull()?.takeIf { it.name == name && it.directory == directory }

    fun add(document: PublishDocument) {
        check(!containsIdentity(document.identity)) { "系统文件夹返回了已存在的文件。" }
        byIdentity[document.identity] = document
        byName.getOrPut(nameKey(document.name)) { mutableListOf() }.add(document)
    }

    private fun nameKey(name: String): String = name.lowercase(Locale.ROOT)
}

internal class PublishTree(private val resolver: ContentResolver, val tree: Uri) {
    init {
        if (!DocumentsContract.isTreeUri(tree) || resolver.persistedUriPermissions.none {
                it.uri == tree && it.isReadPermission && it.isWritePermission
            }) throw SecurityException("系统文件夹授权已失效。")
    }

    val root: Uri = DocumentsContract.buildDocumentUriUsingTree(tree, DocumentsContract.getTreeDocumentId(tree))

    fun hasStableIdentity(document: Uri): Boolean =
        hasStablePublishId(document.authority, DocumentsContract.getDocumentId(document))

    fun children(parent: Uri): PublishChildren {
        val childUri = DocumentsContract.buildChildDocumentsUriUsingTree(tree, DocumentsContract.getDocumentId(parent))
        val columns = arrayOf(Document.COLUMN_DOCUMENT_ID, Document.COLUMN_DISPLAY_NAME, Document.COLUMN_MIME_TYPE)
        return resolver.query(childUri, columns, null, null, null)?.use { rows ->
            PublishChildren(buildList {
                while (rows.moveToNext()) add(PublishDocument(
                    DocumentsContract.buildDocumentUriUsingTree(tree, rows.getString(0)).toString(),
                    rows.getString(1), rows.getString(2) == Document.MIME_TYPE_DIR,
                ))
            })
        } ?: throw IOException("无法列出文件夹中的文件。")
    }

    fun parent(segments: List<String>, create: Boolean, check: () -> Unit = {}): Uri? {
        var parent = root
        for (segment in segments) {
            check()
            val siblings = children(parent)
            parent = siblings.uniqueNamed(segment, directory = true)?.uri ?: if (create) {
                create(parent, siblings, Document.MIME_TYPE_DIR, segment).uri
            } else return null
        }
        return parent
    }

    fun create(parent: Uri, siblings: PublishChildren, mime: String, name: String): PublishDocument {
        check(!siblings.containsName(name)) { "系统文件夹中已有同名文件或目录。" }
        val uri = DocumentsContract.createDocument(resolver, parent, mime, name)
            ?: throw IOException("系统文件夹拒绝新建文件或目录。")
        val identity = uri.toString()
        check(!siblings.containsIdentity(identity)) { "系统文件夹返回了已存在的文件。" }
        val document = PublishDocument(identity, name, mime == Document.MIME_TYPE_DIR)
        // Confirm the provider created a new item of the requested type and with the requested name.
        val columns = arrayOf(Document.COLUMN_DISPLAY_NAME, Document.COLUMN_MIME_TYPE)
        val matches = resolver.query(uri, columns, null, null, null)?.use { row ->
            row.moveToFirst() && row.getString(0) == name &&
                (row.getString(1) == Document.MIME_TYPE_DIR) == document.directory
        }
        if (matches != true) throw IOException("系统文件夹改写了文件或目录名称。")
        siblings.add(document)
        return document
    }
}

internal fun publishChecksum(input: InputStream, check: () -> Unit = {}, expectedSize: Long? = null,
    copy: (ByteArray, Int) -> Unit = { _, _ -> }): Pair<Long, String> {
    val digest = MessageDigest.getInstance("SHA-256")
    var size = 0L
    val buffer = ByteArray(256 * 1024)
    while (true) {
        check()
        val length = input.read(buffer)
        if (length < 0) break
        if (expectedSize != null) check(length <= expectedSize - size) { "文件长度与清单不一致。" }
        digest.update(buffer, 0, length)
        copy(buffer, length)
        size += length
    }
    check(expectedSize == null || size == expectedSize) { "文件长度与清单不一致。" }
    return size to digest.digest().publishHex()
}
