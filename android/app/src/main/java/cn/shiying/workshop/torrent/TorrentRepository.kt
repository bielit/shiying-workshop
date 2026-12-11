package cn.shiying.workshop.torrent

import android.content.ContentValues
import android.database.Cursor
import android.database.sqlite.SQLiteDatabase
import cn.shiying.workshop.DownloadDestination
import cn.shiying.workshop.data.TaskDb
import cn.shiying.workshop.data.TaskRepository
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import org.json.JSONArray
import org.json.JSONObject

class TorrentRepository(private val helper: TaskDb, private val settings: TaskRepository) {
    private val db get() = helper.writableDatabase
    private val mutableTasks = MutableStateFlow<List<TorrentTask>>(emptyList())
    private val tasksById = mutableMapOf<String, TorrentTask>()
    private val mutableCollections = MutableStateFlow<List<TorrentCollection>>(emptyList())
    val tasks = mutableTasks.asStateFlow()
    val collections = mutableCollections.asStateFlow()

    @Synchronized
    fun recover() {
        transaction {
            execSQL("UPDATE torrent_tasks SET content_state='queued' WHERE content_state='downloading'")
            execSQL("""UPDATE torrent_tasks SET content_state=CASE WHEN user_intent='cancel' THEN 'cancelled'
                ELSE 'queued' END WHERE content_state='publishing'""")
        }
        refreshTasks()
        refreshCollections()
    }

    fun preferences(): TorrentPreferences {
        val values = settings.settings.value
        fun get(name: String) = values["torrent_$name"]
        return TorrentPreferences(
            wifiOnly = get("wifi_only")?.toBooleanStrictOrNull() ?: true,
            seedMode = get("seed_mode")?.takeIf { it in setOf("stop", "moderate", "forever") } ?: "stop",
            shareRatio = get("share_ratio")?.toDoubleOrNull()?.takeIf { it in 0.1..100.0 } ?: 1.0,
            seedMinutes = get("seed_minutes")?.toIntOrNull()?.coerceIn(1, 43_200) ?: 30,
            uploadLimitKbps = get("upload_limit_kbps")?.toIntOrNull()?.coerceIn(0, 1_000_000) ?: 1500,
            downloadLimitKbps = get("download_limit_kbps")?.toIntOrNull()?.coerceIn(0, 1_000_000) ?: 0,
            useProxy = get("use_proxy")?.toBooleanStrictOrNull() ?: false,
            trackers = filterTrackers(runCatching { JSONArray(get("trackers") ?: "[]").strings() }.getOrDefault(emptyList())),
            trackersUpdatedAt = get("trackers_updated_at")?.toLongOrNull(),
        )
    }

    fun updatePreferences(prefs: TorrentPreferences) {
        val safe = prefs.validated()
        settings.settings(mapOf(
            "torrent_wifi_only" to safe.wifiOnly.toString(),
            "torrent_seed_mode" to safe.seedMode,
            "torrent_share_ratio" to safe.shareRatio.toString(),
            "torrent_seed_minutes" to safe.seedMinutes.toString(),
            "torrent_upload_limit_kbps" to safe.uploadLimitKbps.toString(),
            "torrent_download_limit_kbps" to safe.downloadLimitKbps.toString(),
            "torrent_use_proxy" to safe.useProxy.toString(),
            "torrent_trackers" to JSONArray(safe.trackers).toString(),
            "torrent_trackers_updated_at" to (safe.trackersUpdatedAt?.toString() ?: ""),
        ))
    }

    @Synchronized
    fun find(id: String) = tasksById[id]

    // The coordinator serializes mutations. Checking inside the write transaction also protects direct callers.
    @Synchronized
    fun insert(task: TorrentTask, files: List<TorrentFileEntry> = emptyList()): String {
        val id = transaction {
            duplicate(task.infohashV1, task.infohashV2, task.id)?.let { return@transaction it }
            insertOrThrow("torrent_tasks", null, task.values())
            writeFiles(task.id, files)
            task.id
        }
        refreshTasks()
        return id
    }

    @Synchronized
    fun storeManifest(task: TorrentTask, files: List<TorrentFileEntry>): Boolean {
        val updated = transaction {
            if (duplicate(task.infohashV1, task.infohashV2, task.id) != null) return@transaction false
            check(update("torrent_tasks", task.values(), "id=?", arrayOf(task.id)) == 1)
            delete("torrent_files", "task_id=?", arrayOf(task.id))
            writeFiles(task.id, files)
            true
        }
        refreshTasks()
        return updated
    }

    @Synchronized
    fun save(task: TorrentTask) {
        check(db.update("torrent_tasks", task.values(), "id=?", arrayOf(task.id)) == 1)
        refreshTasks()
    }

    @Synchronized
    fun saveProgress(progress: List<TorrentTask>, force: Boolean = false) {
        if (progress.isEmpty()) return
        val changed = progress.mapNotNull { sample ->
            tasksById[sample.id]?.mergeProgress(sample, force)
        }.associateBy { it.id }
        if (changed.isEmpty()) return
        transaction {
            for (task in changed.values) check(update("torrent_tasks", ContentValues().apply {
                put("downloaded_bytes", task.downloadedBytes)
                put("uploaded_bytes", task.uploadedBytes)
                put("seeding_seconds", task.seedingSeconds)
                put("updated_at", task.updatedAt)
            }, "id=?", arrayOf(task.id)) == 1)
        }
        tasksById.putAll(changed)
        mutableTasks.value = mutableTasks.value.map { changed[it.id] ?: it }
    }

    @Synchronized
    fun select(task: TorrentTask, indices: Set<Int>) {
        transaction {
            val existing = listFiles(task.id)
            val selectedBytes = selectedTorrentBytes(existing, indices)
            for (file in existing) {
                val selected = file.fileIndex in indices
                if (selected == file.selected) continue
                val values = ContentValues().apply { put("selected", selected) }
                update("torrent_files", values, "task_id=? AND file_index=?", arrayOf(task.id, file.fileIndex.toString()))
            }
            check(update("torrent_tasks", task.copy(selectedBytes = selectedBytes).values(), "id=?", arrayOf(task.id)) == 1)
        }
        refreshTasks()
    }

    fun listFiles(taskId: String): List<TorrentFileEntry> = db.query("torrent_files", null, "task_id=?",
        arrayOf(taskId), null, null, "file_index").use { c ->
        buildList { while (c.moveToNext()) add(TorrentFileEntry(c.int("file_index"), c.text("rel_path"),
            c.text("norm_key"), c.long("size_bytes"), c.bool("is_pad"), c.bool("selected"))) }
    }

    fun collectionFiles(collectionId: String): List<TorrentAssetFile> = db.query("torrent_asset_files", null,
        "collection_id=?", arrayOf(collectionId), null, null, "file_index").use { c ->
        buildList { while (c.moveToNext()) add(TorrentAssetFile(c.text("id"), c.text("collection_id"),
            c.int("file_index"), c.text("rel_path"), c.text("uri"), c.text("mime"), c.long("size_bytes"),
            c.text("sha256"), c.text("status"))) }
    }

    @Synchronized
    internal fun finishPublication(task: TorrentTask, collection: TorrentCollection, files: List<TorrentAssetFile>) {
        transaction {
            insertOrThrow("torrent_collections", null, ContentValues().apply {
                put("id", collection.id)
                put("task_id", collection.taskId)
                put("title", collection.title)
                put("display_folder", collection.displayFolder)
                put("folder_uri", collection.folderUri)
                put("file_count", collection.fileCount)
                put("total_bytes", collection.totalBytes)
                put("status", collection.status)
                put("created_at", collection.createdAt)
            })
            for (file in files) insertOrThrow("torrent_asset_files", null, ContentValues().apply {
                put("id", file.id)
                put("collection_id", file.collectionId)
                put("file_index", file.fileIndex)
                put("rel_path", file.relPath)
                put("uri", file.uri)
                put("mime", file.mime)
                put("size_bytes", file.sizeBytes)
                put("sha256", file.sha256)
                put("status", file.status)
            })
            check(update("torrent_tasks", task.values(), "id=?", arrayOf(task.id)) == 1)
        }
        refreshCollections()
        refreshTasks()
    }

    @Synchronized
    fun delete(taskId: String) {
        db.delete("torrent_tasks", "id=?", arrayOf(taskId))
        refreshTasks()
    }

    private fun SQLiteDatabase.duplicate(v1: String?, v2: String?, exclude: String): String? {
        val clauses = listOfNotNull(v1?.let { "infohash_v1=?" }, v2?.let { "infohash_v2=?" })
        if (clauses.isEmpty()) return null
        val args = (listOf(exclude) + listOfNotNull(v1, v2)).toTypedArray()
        val match = clauses.joinToString(" OR ")
        return rawQuery("""SELECT id FROM torrent_tasks WHERE id<>? AND ($match)
            AND content_state NOT IN ('cancelled','failed')
            AND (content_state <> 'published' OR share_state='seeding') LIMIT 1""", args).use {
            if (it.moveToFirst()) it.getString(0) else null
        }
    }

    private fun SQLiteDatabase.writeFiles(id: String, files: List<TorrentFileEntry>) {
        for (file in files) insertOrThrow("torrent_files", null, ContentValues().apply {
            put("task_id", id)
            put("file_index", file.fileIndex)
            put("rel_path", file.relPath)
            put("norm_key", file.normKey)
            put("size_bytes", file.sizeBytes)
            put("is_pad", file.isPad)
            put("selected", file.selected)
        })
    }

    private fun refreshTasks() {
        val snapshot = db.query("torrent_tasks", null, null, null, null, null,
            "created_at DESC, rowid DESC").use { c -> buildList { while (c.moveToNext()) add(c.task()) } }
        tasksById.clear()
        snapshot.associateByTo(tasksById) { it.id }
        mutableTasks.value = snapshot
    }

    private fun refreshCollections() {
        mutableCollections.value = db.query("torrent_collections", null, null, null, null, null,
            "created_at DESC, rowid DESC").use { c ->
            buildList {
                while (c.moveToNext()) add(TorrentCollection(c.text("id"), c.optional("task_id"), c.text("title"),
                    c.text("display_folder"), c.optional("folder_uri"), c.int("file_count"), c.long("total_bytes"),
                    c.text("status"), c.long("created_at")))
            }
        }
    }

    private inline fun <T> transaction(block: SQLiteDatabase.() -> T): T {
        val database = db
        database.beginTransaction()
        return try {
            database.block().also { database.setTransactionSuccessful() }
        } finally {
            database.endTransaction()
        }
    }

    private fun TorrentTask.values() = ContentValues().apply {
        put("id", id)
        put("source_kind", sourceKind)
        put("title", title)
        put("infohash_v1", infohashV1)
        put("infohash_v2", infohashV2)
        put("source_ref", JSONObject().put("magnet", source.magnet).put("fileName", source.fileName)
            .put("trackers", JSONArray(source.trackers)).toString())
        put("content_state", contentState)
        put("share_state", shareState)
        put("user_intent", userIntent)
        put("destination_json", destination?.toJson()?.toString())
        put("sequential", sequential)
        put("is_private", isPrivate)
        put("is_multi_file", isMultiFile)
        put("piece_length", pieceLength)
        put("total_bytes", totalBytes)
        put("selected_bytes", selectedBytes)
        put("downloaded_bytes", downloadedBytes)
        put("uploaded_bytes", uploadedBytes)
        put("seeding_seconds", seedingSeconds)
        put("policy_json", JSONObject().put("seedMode", policy.seedMode).put("shareRatio", policy.shareRatio)
            .put("seedMinutes", policy.seedMinutes).put("manifest", policy.manifest).put("verified", policy.verified).toString())
        put("error_code", errorCode)
        put("error_message", errorMessage)
        put("created_at", createdAt)
        put("updated_at", updatedAt)
    }

    private fun Cursor.task(): TorrentTask {
        val source = JSONObject(text("source_ref"))
        val policy = JSONObject(text("policy_json"))
        return TorrentTask(
            id = text("id"), sourceKind = text("source_kind"), title = text("title"),
            source = TorrentSource(source.stringOrNull("magnet"), source.stringOrNull("fileName"),
                source.optJSONArray("trackers")?.strings().orEmpty()),
            policy = TorrentTaskPolicy(policy.optString("seedMode", "stop"), policy.optDouble("shareRatio", 1.0),
                policy.optInt("seedMinutes", 30), policy.optBoolean("manifest"), policy.optBoolean("verified")),
            infohashV1 = optional("infohash_v1"), infohashV2 = optional("infohash_v2"),
            contentState = text("content_state"), shareState = text("share_state"), userIntent = text("user_intent"),
            destination = optional("destination_json")?.let { DownloadDestination.fromJson(JSONObject(it)) },
            sequential = bool("sequential"), isPrivate = bool("is_private"), isMultiFile = bool("is_multi_file"),
            pieceLength = int("piece_length"), totalBytes = long("total_bytes"), selectedBytes = long("selected_bytes"),
            downloadedBytes = long("downloaded_bytes"), uploadedBytes = long("uploaded_bytes"),
            seedingSeconds = getDouble(getColumnIndexOrThrow("seeding_seconds")), errorCode = optional("error_code"),
            errorMessage = optional("error_message"), createdAt = long("created_at"), updatedAt = long("updated_at"),
        )
    }
}

internal fun selectedTorrentBytes(files: List<TorrentFileEntry>, indices: Set<Int>): Long {
    val sizes = HashMap<Int, Long>(files.size)
    for (file in files) if (!file.isPad) sizes[file.fileIndex] = file.sizeBytes
    require(indices.isNotEmpty() && sizes.keys.containsAll(indices)) { "请从清单中选择要下载的文件。" }
    return indices.sumOf { sizes.getValue(it) }
}

private fun JSONArray.strings(): List<String> = List(length()) { optString(it) }
private fun JSONObject.stringOrNull(name: String): String? = if (isNull(name)) null else getString(name)
private fun Cursor.text(name: String): String = getString(getColumnIndexOrThrow(name))
private fun Cursor.optional(name: String): String? = getString(getColumnIndexOrThrow(name))
private fun Cursor.int(name: String): Int = getInt(getColumnIndexOrThrow(name))
private fun Cursor.long(name: String): Long = getLong(getColumnIndexOrThrow(name))
private fun Cursor.bool(name: String): Boolean = int(name) != 0
