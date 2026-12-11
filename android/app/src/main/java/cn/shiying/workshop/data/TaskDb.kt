package cn.shiying.workshop.data

import android.content.Context
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper

class TaskDb(context: Context) : SQLiteOpenHelper(context, "workshop.db", null, 8) {
    init { setWriteAheadLoggingEnabled(true) }

    override fun onConfigure(db: SQLiteDatabase) {
        db.setForeignKeyConstraintsEnabled(true)
        db.rawQuery("PRAGMA busy_timeout=5000", null).use { it.moveToFirst() }
    }

    override fun onCreate(db: SQLiteDatabase) {
        db.execSQL("CREATE TABLE batches(id TEXT PRIMARY KEY, created INTEGER NOT NULL)")
        db.execSQL("CREATE TABLE sources(id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES batches(id), title TEXT NOT NULL, kind TEXT NOT NULL)")
        db.execSQL("""CREATE TABLE jobs(
            id TEXT PRIMARY KEY, source_id TEXT NOT NULL REFERENCES sources(id),
            state TEXT NOT NULL, stage TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 0,
            updated INTEGER NOT NULL, options TEXT NOT NULL, details TEXT NOT NULL DEFAULT '{}')""")
        db.execSQL("CREATE INDEX job_queue ON jobs(state, updated)")
        db.execSQL("CREATE TABLE checkpoints(job_id TEXT PRIMARY KEY REFERENCES jobs(id), attempt INTEGER NOT NULL, data TEXT NOT NULL)")
        db.execSQL("""CREATE TABLE assets(
            id TEXT PRIMARY KEY, owner TEXT NOT NULL, uri TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
            mime TEXT NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL, duration INTEGER,
            pending INTEGER NOT NULL, created INTEGER NOT NULL,
            category TEXT NOT NULL DEFAULT 'media', source_url TEXT, display_folder TEXT, folder_uri TEXT,
            tree_stage_name TEXT, UNIQUE(owner))""")
        db.execSQL("CREATE TABLE settings(name TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execSQL("""CREATE TABLE submissions(id TEXT PRIMARY KEY, device TEXT NOT NULL,
            batch_id TEXT, fingerprint TEXT NOT NULL, created INTEGER NOT NULL)""")
        createDiagnosticTable(db)
        createHistoryTable(db)
        addHistoryOutcomes(db)
        createTorrentTables(db)
    }

    override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) {
        require(oldVersion in 1..7 && newVersion in 2..8 && oldVersion < newVersion)
        if (oldVersion < 2) createDiagnosticTable(db)
        if (oldVersion < 3 && newVersion >= 3) createHistoryTable(db)
        if (oldVersion < 4 && newVersion >= 4) {
            db.execSQL("ALTER TABLE assets ADD COLUMN category TEXT NOT NULL DEFAULT 'media'")
            db.execSQL("ALTER TABLE assets ADD COLUMN source_url TEXT")
            db.execSQL("ALTER TABLE assets ADD COLUMN display_folder TEXT")
        }
        if (oldVersion < 5 && newVersion >= 5) db.execSQL("ALTER TABLE assets ADD COLUMN folder_uri TEXT")
        if (oldVersion < 6 && newVersion >= 6) addHistoryOutcomes(db)
        if (oldVersion < 7 && newVersion >= 7) createTorrentTables(db)
        if (oldVersion < 8 && newVersion >= 8) db.execSQL("ALTER TABLE assets ADD COLUMN tree_stage_name TEXT")
    }

    private fun createTorrentTables(db: SQLiteDatabase) {
        db.execSQL("""CREATE TABLE torrent_tasks(
            id TEXT PRIMARY KEY, source_kind TEXT NOT NULL, title TEXT NOT NULL,
            infohash_v1 TEXT, infohash_v2 TEXT, source_ref TEXT NOT NULL,
            content_state TEXT NOT NULL, share_state TEXT NOT NULL DEFAULT 'none',
            user_intent TEXT NOT NULL DEFAULT 'run', destination_json TEXT,
            sequential INTEGER NOT NULL DEFAULT 0, is_private INTEGER NOT NULL DEFAULT 0,
            is_multi_file INTEGER NOT NULL DEFAULT 0, piece_length INTEGER NOT NULL DEFAULT 0,
            total_bytes INTEGER NOT NULL DEFAULT 0, selected_bytes INTEGER NOT NULL DEFAULT 0,
            downloaded_bytes INTEGER NOT NULL DEFAULT 0, uploaded_bytes INTEGER NOT NULL DEFAULT 0,
            seeding_seconds REAL NOT NULL DEFAULT 0, policy_json TEXT NOT NULL DEFAULT '{}',
            error_code TEXT, error_message TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)""")
        db.execSQL("""CREATE TABLE torrent_files(
            task_id TEXT NOT NULL REFERENCES torrent_tasks(id) ON DELETE CASCADE,
            file_index INTEGER NOT NULL, rel_path TEXT NOT NULL, norm_key TEXT NOT NULL,
            size_bytes INTEGER NOT NULL, is_pad INTEGER NOT NULL DEFAULT 0, selected INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(task_id, file_index))""")
        db.execSQL("""CREATE TABLE torrent_collections(
            id TEXT PRIMARY KEY, task_id TEXT, title TEXT NOT NULL, display_folder TEXT NOT NULL,
            folder_uri TEXT, file_count INTEGER NOT NULL, total_bytes INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'ok', created_at INTEGER NOT NULL)""")
        db.execSQL("""CREATE TABLE torrent_asset_files(
            id TEXT PRIMARY KEY, collection_id TEXT NOT NULL REFERENCES torrent_collections(id) ON DELETE CASCADE,
            file_index INTEGER NOT NULL, rel_path TEXT NOT NULL, uri TEXT NOT NULL, mime TEXT NOT NULL,
            size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'ok')""")
    }

    fun deleteJob(db: SQLiteDatabase, jobId: String) {
        db.delete("checkpoints", "job_id=?", arrayOf(jobId))
        db.delete("jobs", "id=?", arrayOf(jobId))
    }

    private fun createHistoryTable(db: SQLiteDatabase) {
        db.execSQL("""CREATE TABLE parse_history(
            id TEXT PRIMARY KEY, title TEXT NOT NULL, source_url TEXT NOT NULL, is_x INTEGER NOT NULL,
            item_count INTEGER NOT NULL, items_json TEXT NOT NULL, created_at INTEGER NOT NULL)""")
    }

    private fun createDiagnosticTable(db: SQLiteDatabase) {
        db.execSQL("CREATE TABLE recent_diagnostic(id INTEGER PRIMARY KEY CHECK(id=1), details TEXT NOT NULL)")
    }

    private fun addHistoryOutcomes(db: SQLiteDatabase) {
        db.execSQL("ALTER TABLE parse_history ADD COLUMN kind TEXT NOT NULL DEFAULT 'probe_url'")
        db.execSQL("ALTER TABLE parse_history ADD COLUMN state TEXT NOT NULL DEFAULT 'completed'")
        db.execSQL("ALTER TABLE parse_history ADD COLUMN details TEXT NOT NULL DEFAULT '{}'")
    }
}
