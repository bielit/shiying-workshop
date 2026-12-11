"""SQLite v5 tables for the independent torrent queue and published collections."""

DISPATCH_FILTER = """
    (content_state IN ('metadata','queued','downloading') AND user_intent='run') OR
    (content_state IN ('queued','publishing') AND user_intent!='cancel'
        AND json_extract(policy_json,'$.verified')) OR
    (content_state IN ('published','failed') AND user_intent='run' AND share_state IN ('none','seeding')
        AND json_extract(policy_json,'$.verified') AND json_extract(policy_json,'$.seedMode')!='stop')
"""
DISPATCH_INDEX = f"""CREATE INDEX IF NOT EXISTS torrent_dispatch_pending
    ON torrent_tasks(created_at,id) WHERE {DISPATCH_FILTER}"""

TORRENT_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS torrent_tasks (
        id TEXT PRIMARY KEY,
        origin TEXT NOT NULL CHECK (origin IN ('desktop','automation')),
        source_kind TEXT NOT NULL CHECK (source_kind IN ('magnet','file')),
        source_ref BLOB NOT NULL CHECK (typeof(source_ref) = 'blob'),
        infohash_v1 TEXT, infohash_v2 TEXT,
        title TEXT NOT NULL DEFAULT '', destination TEXT NOT NULL DEFAULT '',
        content_state TEXT NOT NULL CHECK (content_state IN
            ('metadata','awaiting_selection','queued','downloading','publishing','published','failed','cancelled')),
        share_state TEXT NOT NULL DEFAULT 'none' CHECK (share_state IN
            ('none','seeding','stopped_manual','stopped_ratio','stopped_time')),
        user_intent TEXT NOT NULL DEFAULT 'run' CHECK (user_intent IN ('run','pause','stop_seed','cancel')),
        generation INTEGER NOT NULL DEFAULT 1,
        sequential INTEGER NOT NULL DEFAULT 0,
        policy_json TEXT NOT NULL DEFAULT '{}',
        downloaded_bytes INTEGER NOT NULL DEFAULT 0,
        wanted_done INTEGER,
        uploaded_bytes INTEGER NOT NULL DEFAULT 0,
        selected_bytes INTEGER NOT NULL DEFAULT 0,
        total_bytes INTEGER NOT NULL DEFAULT 0,
        seeding_seconds REAL NOT NULL DEFAULT 0,
        resume_gen INTEGER NOT NULL DEFAULT 0,
        error_code TEXT, error_message TEXT, auto_request_id TEXT,
        created_at REAL NOT NULL, updated_at REAL NOT NULL
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS torrent_tasks_active_v1 ON torrent_tasks(infohash_v1)
        WHERE infohash_v1 IS NOT NULL AND content_state NOT IN ('failed','cancelled')""",
    """CREATE UNIQUE INDEX IF NOT EXISTS torrent_tasks_active_v2 ON torrent_tasks(infohash_v2)
        WHERE infohash_v2 IS NOT NULL AND content_state NOT IN ('failed','cancelled')""",
    """CREATE INDEX IF NOT EXISTS torrent_tasks_state
        ON torrent_tasks(content_state, share_state, updated_at)""",
    """CREATE TABLE IF NOT EXISTS torrent_files (
        task_id TEXT NOT NULL REFERENCES torrent_tasks(id) ON DELETE CASCADE,
        file_index INTEGER NOT NULL, rel_path TEXT NOT NULL, norm_key TEXT NOT NULL,
        size_bytes INTEGER NOT NULL, selected INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (task_id, file_index)
    )""",
    """CREATE TABLE IF NOT EXISTS torrent_collections (
        id TEXT PRIMARY KEY, task_id TEXT, title TEXT NOT NULL, root_path TEXT NOT NULL,
        file_count INTEGER NOT NULL, total_bytes INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'published', created_at REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS torrent_asset_files (
        id TEXT PRIMARY KEY, collection_id TEXT NOT NULL REFERENCES torrent_collections(id),
        file_index INTEGER NOT NULL, rel_path TEXT NOT NULL, abs_path TEXT NOT NULL,
        size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL, mime TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'published', UNIQUE(collection_id, file_index)
    )""",
    """CREATE TABLE IF NOT EXISTS torrent_publish_intents (
        task_id TEXT PRIMARY KEY REFERENCES torrent_tasks(id) ON DELETE CASCADE,
        collection_id TEXT NOT NULL, payload_json TEXT NOT NULL, created_at REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS torrent_bot_owners (
        task_id TEXT PRIMARY KEY REFERENCES torrent_tasks(id) ON DELETE CASCADE,
        key_id TEXT NOT NULL REFERENCES auto_keys(id)
    )""",
    """CREATE TABLE IF NOT EXISTS torrent_bot_requests (
        created_at REAL NOT NULL, key_id TEXT NOT NULL, caller_hash TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS torrent_bot_requests_time ON torrent_bot_requests(created_at)",
)
