package cn.shiying.workshop.data

import android.content.ContentValues
import android.database.Cursor
import android.database.sqlite.SQLiteDatabase
import android.util.Log
import cn.shiying.workshop.Diagnostic
import cn.shiying.workshop.FINISHED_JOB_STATES
import cn.shiying.workshop.ACTIVE_LOCAL_JOB_STATES
import cn.shiying.workshop.OpenCategory
import cn.shiying.workshop.PreviewMedia
import cn.shiying.workshop.QueueSection
import cn.shiying.workshop.SourceLink
import cn.shiying.workshop.extractLinks
import cn.shiying.workshop.newId
import cn.shiying.workshop.redactSearchLink
import cn.shiying.workshop.text
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import org.json.JSONArray
import org.json.JSONObject

data class LocalJob(val id: String, val batch: String, val title: String, val kind: String, val state: String,
    val stage: String, val attempt: Int, val options: JSONObject, val details: JSONObject)
data class LocalAsset(val id: String, val owner: String, val uri: String, val name: String, val mime: String,
    val size: Long, val sha256: String, val duration: Long?, val pending: Boolean,
    val created: Long = System.currentTimeMillis(), val category: String = "media",
    val sourceUrl: String? = null, val displayFolder: String? = null, val folderUri: String? = null,
    val treeStageName: String? = null)
data class EnqueueItem(val title: String, val kind: String, val options: JSONObject, val url: String? = null,
    val id: String = newId())
data class ParseHistory(val id: String, val title: String, val sourceUrl: String, val isX: Boolean,
    val count: Int, val createdAt: Long, val kind: String, val state: String, val details: JSONObject)

data class Submission(val id: String, val device: String, val fingerprint: String, val batchId: String?)

class TaskRepository(private val helper: TaskDb, private val secrets: SecretStore,
    private val discardWork: (LocalJob) -> Unit = {}) {
    private val db get() = helper.writableDatabase
    private val mutableJobs = MutableStateFlow<List<LocalJob>>(emptyList())
    private val mutableAssets = MutableStateFlow<List<LocalAsset>>(emptyList())
    private val mutableSettings = MutableStateFlow<Map<String, String>>(emptyMap())
    private val mutableRecentDiagnostic = MutableStateFlow<Diagnostic?>(null)
    private val mutableHistory = MutableStateFlow<List<ParseHistory>>(emptyList())
    val history = mutableHistory.asStateFlow()
    val jobs = mutableJobs.asStateFlow()
    val assets = mutableAssets.asStateFlow()
    val settings = mutableSettings.asStateFlow()
    val recentDiagnostic = mutableRecentDiagnostic.asStateFlow()
    private val lastUpdate = mutableMapOf<String, Long>()

    @Synchronized
    fun initialize() {
        val removals = queryJobs("j.state='cancelling'", emptyArray(), "j.rowid")
            .filter { it.details.optBoolean("removeAfterStop") }
        deleteStopped(removals)
        db.execSQL("""UPDATE jobs SET
            state=CASE WHEN state='cancelling' THEN 'cancelled' ELSE 'paused' END,
            stage='', details='{"message":"上次中断"}'
            WHERE state IN ('running','pausing','cancelling')""")
        refreshJobs()
        refreshAssets()
        refreshSettings()
        refreshHistory()
        db.rawQuery("SELECT details FROM recent_diagnostic WHERE id=1", null).use {
            if (it.moveToFirst()) mutableRecentDiagnostic.value = Diagnostic.fromJson(JSONObject(it.getString(0)))
        }
    }

    @Synchronized
    fun recordParse(source: SourceLink, items: List<PreviewMedia>) {
        if (items.isEmpty()) return
        val snapshot = JSONArray(items.map { row ->
            JSONObject(row.details.toString()).apply { remove("covers") }
        })
        saveParse(items.first().title, source.selectedUrl, source.xPost, items.size, snapshot, "probe_url", "completed")
    }

    @Synchronized
    fun recordProbe(url: String, title: String, kind: String, error: String? = null, diagnostic: Diagnostic? = null) {
        val details = JSONObject().put("message", error).put("debug", diagnostic?.toJson())
        saveParse(title, url, false, if (error == null) 1 else 0, JSONArray(), kind,
            if (error == null) "completed" else "failed", details)
    }

    private fun saveParse(title: String, url: String, isX: Boolean, count: Int, items: JSONArray,
        kind: String, state: String, details: JSONObject = JSONObject()) {
        val id = newId()
        val privateLink = kind == "probe_file" || state == "failed"
        if (privateLink) secrets.put("parse-$id", url)
        val expired = mutableListOf<String>()
        try {
            transaction {
                execSQL("""INSERT INTO parse_history(id,title,source_url,is_x,item_count,items_json,created_at,kind,state,details)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    arrayOf<Any>(id, title, if (privateLink) redactSearchLink(url) else url,
                        if (isX) 1 else 0, count, items.toString(), System.currentTimeMillis(), kind, state, details.toString()))
                rawQuery("""SELECT id FROM parse_history WHERE kind=?
                    ORDER BY created_at DESC, rowid DESC LIMIT -1 OFFSET 20""", arrayOf(kind)).use { cursor ->
                    while (cursor.moveToNext()) expired += cursor.getString(0)
                }
                expired.forEach { delete("parse_history", "id=?", arrayOf(it)) }
            }
        } catch (e: Exception) {
            if (privateLink) secrets.clear("parse-$id")
            throw e
        }
        expired.forEach { secrets.clear("parse-$it") }
        refreshHistory()
    }

    fun parseLink(record: ParseHistory): String =
        runCatching { secrets.get("parse-${record.id}") }.getOrNull() ?: record.sourceUrl

    fun jobLink(id: String): String? = runCatching { secrets.get("url-$id") }.getOrNull()

    @Synchronized
    fun parsedMedia(id: String): List<PreviewMedia> =
        db.rawQuery("SELECT source_url,is_x,items_json FROM parse_history WHERE id=?", arrayOf(id)).use { c ->
            if (!c.moveToFirst()) return@use emptyList()
            val url = c.getString(0)
            val isX = c.getInt(1) != 0
            val source = if (isX) extractLinks(url).firstOrNull() ?: SourceLink(url, true)
                else SourceLink(url, false)
            val rows = JSONArray(c.getString(2))
            List(rows.length()) { index ->
                val item = rows.getJSONObject(index)
                PreviewMedia(newId(), item.optString("title", "未命名媒体"), source, details = item)
            }
        }

    @Synchronized
    fun removeParse(id: String?) {
        val records = mutableHistory.value.filter { id == null || it.id == id }
        transaction { records.forEach { delete("parse_history", "id=?", arrayOf(it.id)) } }
        records.forEach { secrets.clear("parse-${it.id}") }
        refreshHistory()
    }

    private fun refreshHistory() {
        mutableHistory.value = db.rawQuery("""SELECT id,title,source_url,is_x,item_count,created_at,kind,state,details
            FROM parse_history ORDER BY created_at DESC, rowid DESC""", null).use { c ->
            buildList {
                while (c.moveToNext()) add(ParseHistory(c.getString(0), c.getString(1), c.getString(2),
                    c.getInt(3) != 0, c.getInt(4), c.getLong(5), c.getString(6), c.getString(7), JSONObject(c.getString(8))))
            }
        }
    }

    @Synchronized
    fun recordDiagnostic(diagnostic: Diagnostic) {
        db.writeDiagnostic(diagnostic)
        mutableRecentDiagnostic.value = diagnostic
    }

    private fun SQLiteDatabase.writeDiagnostic(diagnostic: Diagnostic) {
        execSQL("INSERT OR REPLACE INTO recent_diagnostic VALUES(1,?)", arrayOf(diagnostic.toJson().toString()))
    }

    @Synchronized
    fun enqueue(items: List<EnqueueItem>) {
        for (item in items) item.url?.let { secrets.put("url-" + item.id, it) }
        transaction {
            for (chunk in items.chunked(100)) {
                val batch = newId()
                val now = System.currentTimeMillis()
                execSQL("INSERT INTO batches VALUES(?,?)", arrayOf<Any?>(batch, now))
                for (item in chunk) {
                    val source = newId()
                    execSQL("INSERT INTO sources VALUES(?,?,?,?)", arrayOf(source, batch, item.title, item.kind))
                    execSQL("""INSERT INTO jobs(id,source_id,state,stage,updated,options) VALUES(?,?,'queued','',?,?)""",
                        arrayOf<Any?>(item.id, source, now, item.options.toString()))
                }
            }
        }
        refreshJobs()
    }

    @Synchronized
    fun claim(): LocalJob? {
        var job: LocalJob? = null
        transaction {
            job = queryJobs("j.state='queued'", emptyArray(), "j.updated,j.rowid LIMIT 1").firstOrNull()
            job?.let {
                execSQL("""UPDATE jobs SET state='running',stage='',details='{}',attempt=attempt+1,
                    updated=? WHERE id=?""", arrayOf<Any?>(System.currentTimeMillis(), it.id))
            }
        }
        refreshJobs()
        return job?.let { it.copy(state = "running", stage = "", attempt = it.attempt + 1, details = JSONObject()) }
    }

    @Synchronized
    fun action(id: String, action: String): Boolean {
        val old = findJob(id) ?: return false
        val state = when (action) {
            "pause" -> when (old.state) { "running" -> "pausing"; "queued" -> "paused"; else -> null }
            "cancel" -> when (old.state) {
                "running", "pausing" -> "cancelling"
                "queued", "paused", "failed" -> "cancelled"
                else -> null
            }
            "resume" -> "queued".takeIf { old.state == "paused" }
            "retry" -> "queued".takeIf { old.state in setOf("failed", "cancelled") }
            else -> null
        } ?: return false
        val changed = db.update("jobs", ContentValues().apply {
            put("state", state); put("updated", System.currentTimeMillis())
            if (state == "queued") { put("stage", ""); put("details", "{}") }
        }, "id=? AND state=?", arrayOf(id, old.state)) > 0
        if (changed) refreshJobs()
        return changed
    }

    // Returns true when the service must stop before the row can be removed.
    @Synchronized
    fun deleteJob(jobId: String): Boolean {
        val job = findJob(jobId) ?: return false
        if (job.state in ACTIVE_LOCAL_JOB_STATES) {
            db.update("jobs", ContentValues().apply {
                put("state", "cancelling")
                put("details", job.details.put("removeAfterStop", true).toString())
            }, "id=?", arrayOf(jobId))
            refreshJobs()
            return true
        }
        deleteStopped(listOf(job))
        return false
    }

    @Synchronized
    fun clearFinishedJobs(section: QueueSection): Int {
        val finished = queryJobs("j.state IN (?,?,?)", FINISHED_JOB_STATES.toTypedArray(), "j.rowid")
            .filter { QueueSection.forKind(it.kind) == section }
        deleteStopped(finished)
        return finished.size
    }

    private fun deleteStopped(jobs: List<LocalJob>) {
        if (jobs.isEmpty()) return
        transaction { jobs.forEach { helper.deleteJob(this, it.id) } }
        jobs.forEach { lastUpdate.remove(it.id) }
        refreshJobs()
        // These paths are private. Published assets and their content URIs are independent.
        for (job in jobs) {
            runCatching { discardWork(job) }.onFailure { Log.w("WorkshopQueue", "私有临时文件未清理", it) }
            secrets.clear("url-" + job.id)
        }
    }

    @Synchronized
    fun progress(job: LocalJob, patch: JSONObject, checkpoint: Boolean) {
        val old = findJob(job.id) ?: return
        if (old.attempt != job.attempt || old.state != "running") return
        val stage = patch.text("stage") ?: old.stage
        val now = System.currentTimeMillis()
        if (!checkpoint && stage == old.stage && now - (lastUpdate[job.id] ?: 0) < 950) return
        val details = if (old.stage != stage) JSONObject().apply {
            listOf("strategy", "reason").forEach { key -> if (old.details.has(key)) put(key, old.details.get(key)) }
        } else old.details
        listOf("percent", "receivedBytes", "totalBytes", "bytesPerSecond", "processedMs",
            "etaSeconds", "threads", "message", "code", "strategy", "reason").forEach { key ->
            if (patch.has(key)) details.put(key, patch.get(key))
        }
        transaction {
            if (checkpoint) execSQL("INSERT OR REPLACE INTO checkpoints VALUES(?,?,?)",
                arrayOf<Any?>(job.id, job.attempt, patch.toString()))
            update("jobs", ContentValues().apply {
                put("stage", stage); put("details", details.toString()); put("updated", now)
            }, "id=? AND attempt=?", arrayOf(job.id, job.attempt.toString()))
        }
        lastUpdate[job.id] = now
        refreshJobs()
    }

    @Synchronized
    fun checkpoint(jobId: String): JSONObject? =
        db.rawQuery("SELECT data FROM checkpoints WHERE job_id=?", arrayOf(jobId)).use {
            if (it.moveToFirst()) JSONObject(it.getString(0)) else null
        }

    @Synchronized
    fun finish(job: LocalJob, state: String, message: String? = null, code: String? = null,
        diagnostic: Diagnostic? = null) {
        val old = findJob(job.id) ?: return
        if (old.attempt != job.attempt || old.state !in ACTIVE_LOCAL_JOB_STATES) return
        if (old.details.optBoolean("removeAfterStop")) {
            deleteStopped(listOf(old))
            return
        }
        val end = when {
            state == "completed" -> state
            old.state == "cancelling" -> "cancelled"
            old.state == "pausing" -> "paused"
            else -> state
        }
        if (end == "completed") old.details.put("percent", 100)
        if (message != null && end != "cancelled") old.details.put("message", message)
        if (code != null && end == "failed") old.details.put("code", code)
        val failure = if (end == "failed") {
            val stage = old.stage.ifBlank { "ipc" }
            val info = diagnostic ?: Diagnostic(stage, code ?: "ENGINE", message ?: "处理失败。")
            info.copy(stage = info.stage.ifBlank { stage },
                trace = info.trace.ifEmpty { listOf("任务停在 " + info.stage.ifBlank { stage }) })
        } else null
        failure?.let { old.details.put("debug", it.toJson()) }
        transaction {
            update("jobs", ContentValues().apply {
                put("state", end); put("details", old.details.toString()); put("updated", System.currentTimeMillis())
                failure?.let { put("stage", it.stage) }
            }, "id=? AND attempt=?", arrayOf(job.id, job.attempt.toString()))
            failure?.let { writeDiagnostic(it) }
        }
        if (failure != null) mutableRecentDiagnostic.value = failure
        lastUpdate.remove(job.id)
        refreshJobs()
    }

    @Synchronized
    fun recordAsset(asset: LocalAsset) {
        db.execSQL("""INSERT OR REPLACE INTO assets(id,owner,uri,name,mime,size,sha256,duration,pending,
            created,category,source_url,display_folder,folder_uri,tree_stage_name) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            arrayOf<Any?>(asset.id, asset.owner, asset.uri, asset.name, asset.mime, asset.size, asset.sha256, asset.duration,
                if (asset.pending) 1 else 0, asset.created, asset.category, asset.sourceUrl, asset.displayFolder,
                asset.folderUri, asset.treeStageName))
        refreshAssets()
    }

    @Synchronized
    fun asset(owner: String): LocalAsset? =
        db.rawQuery("SELECT * FROM assets WHERE owner=?", arrayOf(owner)).use {
            if (it.moveToFirst()) it.asset() else null
        }

    @Synchronized
    fun pending(): List<LocalAsset> =
        db.rawQuery("SELECT * FROM assets WHERE pending=1", null).use {
            buildList { while (it.moveToNext()) add(it.asset()) }
        }

    @Synchronized
    fun recoverPublished(owner: String) {
        db.execSQL("""UPDATE jobs SET state='completed',stage='publish',details='{"percent":100}'
            WHERE id=? AND state IN ('paused','queued')""", arrayOf(owner))
        refreshJobs()
    }

    @Synchronized
    fun forgetAsset(owner: String) {
        db.delete("assets", "owner=?", arrayOf(owner))
        refreshAssets()
    }

    @Synchronized
    fun removeFileHistory(id: String) {
        db.delete("assets", "id=? AND category='file' AND pending=0", arrayOf(id))
        refreshAssets()
    }

    @Synchronized
    fun settings(values: Map<String, String>) {
        transaction {
            for ((name, value) in values) execSQL("INSERT OR REPLACE INTO settings VALUES(?,?)", arrayOf(name, value))
        }
        refreshSettings()
    }

    fun setOpenApp(category: OpenCategory, app: Pair<String, String>?, makeDefault: Boolean) {
        val values = mutableMapOf(category.settingsKey to app?.first.orEmpty(),
            (category.settingsKey + "Label") to app?.second.orEmpty())
        if (app != null && makeDefault) values["openMode"] = "custom"
        settings(values)
    }

    @Synchronized
    fun beginSubmission(id: String, device: String, fingerprint: String) {
        db.execSQL("INSERT INTO submissions VALUES(?,?,NULL,?,?)",
            arrayOf<Any?>(id, device, fingerprint, System.currentTimeMillis()))
    }

    @Synchronized
    fun finishSubmission(id: String, batch: String) {
        db.execSQL("UPDATE submissions SET batch_id=? WHERE id=? AND batch_id IS NULL", arrayOf(batch, id))
    }

    @Synchronized
    fun submissions(device: String): List<Submission> = db.rawQuery(
        "SELECT id,device,fingerprint,batch_id FROM submissions WHERE device=? ORDER BY created DESC, rowid DESC",
        arrayOf(device)).use { c ->
        buildList { while (c.moveToNext()) add(Submission(c.getString(0), c.getString(1), c.getString(2), c.getString(3))) }
    }

    @Synchronized
    fun findJob(id: String): LocalJob? = queryJobs("j.id=?", arrayOf(id), "j.rowid").firstOrNull()

    private fun refreshJobs() { mutableJobs.value = queryJobs("1", emptyArray(), "j.rowid DESC") }
    private fun refreshAssets() {
        mutableAssets.value = db.rawQuery("SELECT * FROM assets WHERE pending=0 ORDER BY created DESC", null).use {
            buildList { while (it.moveToNext()) add(it.asset()) }
        }
    }
    private fun refreshSettings() {
        mutableSettings.value = db.rawQuery("SELECT name,value FROM settings", null).use {
            buildMap { while (it.moveToNext()) put(it.getString(0), it.getString(1)) }
        }
    }
    private fun Cursor.asset() = LocalAsset(getString(0), getString(1), getString(2), getString(3),
        getString(4), getLong(5), getString(6), if (isNull(7)) null else getLong(7), getInt(8) != 0,
        getLong(9), getString(10), getString(11), getString(12), getString(13), getString(14))

    private fun queryJobs(where: String, args: Array<String>, order: String): List<LocalJob> =
        db.rawQuery("""SELECT j.id,s.batch_id,s.title,s.kind,j.state,j.stage,j.attempt,j.options,j.details
            FROM jobs j JOIN sources s ON j.source_id=s.id WHERE $where ORDER BY $order""", args).use {
            buildList { while (it.moveToNext()) add(LocalJob(it.getString(0), it.getString(1), it.getString(2),
                it.getString(3), it.getString(4), it.getString(5), it.getInt(6),
                JSONObject(it.getString(7)), JSONObject(it.getString(8)))) }
        }
    private inline fun transaction(block: SQLiteDatabase.() -> Unit) {
        val database = db
        database.beginTransactionNonExclusive()
        try { database.block(); database.setTransactionSuccessful() } finally { database.endTransaction() }
    }

}
