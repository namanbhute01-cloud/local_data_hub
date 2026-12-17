from __future__ import annotations

import logging

from ..config import Settings
from ..util import iso_now
from .connection import connect, tighten_permissions

logger = logging.getLogger(__name__)

MIGRATION_001 = """
CREATE TABLE users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    disabled_at TEXT
);

CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    csrf_token TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    last_seen_at TEXT,
    ip TEXT,
    user_agent TEXT
);
CREATE INDEX idx_sessions_user ON sessions(user_id);

CREATE TABLE auth_throttle (
    key TEXT PRIMARY KEY,
    failures INTEGER NOT NULL DEFAULT 0,
    window_started_at TEXT NOT NULL,
    locked_until TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE source_apps (
    id TEXT PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    disabled_at TEXT
);

CREATE TABLE api_credentials (
    id TEXT PRIMARY KEY,
    source_app_id TEXT NOT NULL REFERENCES source_apps(id) ON DELETE CASCADE,
    key_prefix TEXT NOT NULL UNIQUE,
    key_hash TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    scopes TEXT NOT NULL DEFAULT 'ingest',
    created_at TEXT NOT NULL,
    revoked_at TEXT,
    last_used_at TEXT
);
CREATE INDEX idx_api_credentials_source ON api_credentials(source_app_id);

CREATE TABLE assets (
    asset_id TEXT PRIMARY KEY,
    source_app_id TEXT NOT NULL REFERENCES source_apps(id),
    source_asset_id TEXT NOT NULL,
    source_record_id TEXT,
    asset_type TEXT NOT NULL,
    filename TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
    tags_json TEXT NOT NULL DEFAULT '[]',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    source_url TEXT,
    source_created_at TEXT,
    local_state TEXT NOT NULL DEFAULT 'RECEIVING',
    remote_state TEXT NOT NULL DEFAULT 'NOT_CONFIGURED',
    thumbnail_state TEXT NOT NULL DEFAULT 'PENDING',
    created_at TEXT NOT NULL,
    received_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE (source_app_id, source_asset_id)
);
CREATE INDEX idx_assets_created ON assets(created_at DESC, asset_id DESC);
CREATE INDEX idx_assets_source_created ON assets(source_app_id, created_at DESC, asset_id DESC);
CREATE INDEX idx_assets_type_created ON assets(asset_type, created_at DESC, asset_id DESC);
CREATE INDEX idx_assets_sha ON assets(sha256);
CREATE INDEX idx_assets_remote ON assets(remote_state);

CREATE TABLE ingestion_uploads (
    upload_id TEXT PRIMARY KEY,
    asset_id TEXT NOT NULL REFERENCES assets(asset_id) ON DELETE CASCADE,
    source_app_id TEXT NOT NULL REFERENCES source_apps(id),
    expected_size INTEGER NOT NULL,
    expected_sha256 TEXT NOT NULL,
    state TEXT NOT NULL,
    staging_name TEXT,
    bytes_received INTEGER NOT NULL DEFAULT 0,
    sha256_received TEXT,
    error_code TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    finalized_at TEXT
);
CREATE INDEX idx_uploads_asset ON ingestion_uploads(asset_id);
CREATE INDEX idx_uploads_state ON ingestion_uploads(state);

CREATE TABLE asset_locations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    asset_id TEXT NOT NULL REFERENCES assets(asset_id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    locator TEXT NOT NULL,
    state TEXT NOT NULL,
    size_bytes INTEGER,
    sha256 TEXT,
    md5 TEXT,
    verified_at TEXT,
    last_checked_at TEXT,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (asset_id, provider)
);

CREATE TABLE jobs (
    job_id TEXT PRIMARY KEY,
    job_type TEXT NOT NULL,
    asset_id TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    state TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 8,
    priority INTEGER NOT NULL DEFAULT 100,
    available_at TEXT NOT NULL,
    lease_owner TEXT,
    lease_expires_at TEXT,
    last_error TEXT,
    result_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    UNIQUE (job_type, asset_id)
);
CREATE INDEX idx_jobs_claim ON jobs(state, available_at, priority);
CREATE INDEX idx_jobs_asset ON jobs(asset_id);

CREATE TABLE audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at TEXT NOT NULL,
    event_type TEXT NOT NULL,
    actor_type TEXT NOT NULL,
    actor_id TEXT,
    asset_id TEXT,
    source_app_id TEXT,
    ip TEXT,
    details_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX idx_audit_time ON audit_events(occurred_at DESC, id DESC);
CREATE INDEX idx_audit_asset ON audit_events(asset_id);
CREATE INDEX idx_audit_type ON audit_events(event_type, id DESC);

CREATE TABLE system_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

# Ordered list of (version, name, sql). Never edit an applied migration — add a new one.
MIGRATIONS: list[tuple[int, str, str]] = [
    (1, "initial", MIGRATION_001),
]


def init_db(settings: Settings) -> None:
    """Create data directories, apply pending migrations, enable WAL."""
    settings.ensure_dirs()
    conn = connect(settings)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
        )
        applied = {row["version"] for row in conn.execute("SELECT version FROM schema_migrations")}
        for version, name, sql in MIGRATIONS:
            if version in applied:
                continue
            now = iso_now()
            script = (
                "BEGIN IMMEDIATE;\n"
                f"{sql}\n"
                "INSERT INTO schema_migrations(version, name, applied_at) "
                f"VALUES ({int(version)}, '{name}', '{now}');\n"
                "COMMIT;"
            )
            try:
                conn.executescript(script)
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:  # pragma: no cover
                    pass
                raise
            logger.info("applied database migration", extra={"migration": name, "version": version})
    finally:
        conn.close()
        tighten_permissions(settings)


def schema_version(conn) -> int:
    row = conn.execute("SELECT COALESCE(MAX(version), 0) AS v FROM schema_migrations").fetchone()
    return int(row["v"]) if row else 0
