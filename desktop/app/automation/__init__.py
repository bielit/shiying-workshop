"""Private automation storage and jobs, shared by future transport adapters."""

SCHEMA = (
    """CREATE TABLE auto_keys (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL,
        lookup_id TEXT UNIQUE, digest BLOB, last4 TEXT, created_at REAL NOT NULL,
        revoked_at REAL, epoch INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE auto_runs (
        id TEXT PRIMARY KEY, batch_id TEXT NOT NULL UNIQUE REFERENCES batches(id),
        scope_hash TEXT NOT NULL, spec_hash TEXT NOT NULL, reuse_hash TEXT NOT NULL, spec_json TEXT NOT NULL,
        guard_json TEXT NOT NULL, reserved_bytes INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL, created_at REAL NOT NULL, ready_at REAL, expires_at REAL,
        reuse_count INTEGER NOT NULL DEFAULT 0, preview_json TEXT, result_json TEXT,
        claim_caller TEXT, credential_epoch INTEGER, recovery_count INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE auto_requests (
        id TEXT PRIMARY KEY, key_id TEXT NOT NULL REFERENCES auto_keys(id),
        caller_hash TEXT NOT NULL, idem TEXT, body_hash TEXT NOT NULL, action TEXT NOT NULL,
        run_id TEXT NOT NULL REFERENCES auto_runs(id), state TEXT NOT NULL,
        reused INTEGER NOT NULL DEFAULT 0, preview_json TEXT, error_json TEXT,
        created_at REAL NOT NULL, finished_at REAL, UNIQUE(key_id, idem))""",
    """CREATE TABLE auto_assets (
        id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES auto_runs(id),
        media_id TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('content','cover')),
        relative_path TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
        extension TEXT NOT NULL, mime TEXT NOT NULL, size_bytes INTEGER NOT NULL,
        duration_ms INTEGER, sha256 TEXT NOT NULL, created_at REAL NOT NULL,
        expires_at REAL NOT NULL, status TEXT NOT NULL,
        device TEXT NOT NULL, inode TEXT NOT NULL, work_job TEXT, work_name TEXT,
        UNIQUE(run_id,media_id,role))""",
    """CREATE TABLE auto_security (
        id TEXT PRIMARY KEY, digest BLOB, salt BLOB, params TEXT, epoch INTEGER NOT NULL DEFAULT 0)""",
    "CREATE TABLE auto_login_limits (bucket TEXT PRIMARY KEY, failures INTEGER NOT NULL, locked_until REAL NOT NULL)",
    """CREATE TABLE auto_counts (
        local_day TEXT NOT NULL, metric TEXT NOT NULL, count INTEGER NOT NULL,
        PRIMARY KEY(local_day,metric))""",
    """CREATE UNIQUE INDEX auto_one_active ON auto_runs(scope_hash,spec_hash)
        WHERE state IN ('queued','running','recovering')""",
    "CREATE INDEX auto_cooldown ON auto_runs(scope_hash,spec_hash,state,ready_at DESC)",
    "CREATE INDEX auto_expiry ON auto_assets(status,expires_at,created_at,id)",
    "CREATE INDEX auto_rate ON auto_requests(key_id,caller_hash,created_at)",
    "CREATE INDEX auto_requests_run ON auto_requests(run_id,state)",
    "CREATE INDEX auto_rate_global ON auto_requests(created_at)",
    "CREATE INDEX auto_completed_spec ON auto_runs(scope_hash,reuse_hash,state,ready_at DESC)",
)

