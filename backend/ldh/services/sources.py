from __future__ import annotations

import sqlite3
from typing import Any

from ..db.connection import write_tx
from ..util import iso_now, new_id
from . import audit
from .errors import LDHError
from .security import generate_api_key

SLUG_RE_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789_-")


def validate_slug(slug: str) -> str:
    slug = (slug or "").strip()
    if not (2 <= len(slug) <= 63) or slug[0] not in "abcdefghijklmnopqrstuvwxyz0123456789" or any(c not in SLUG_RE_CHARS for c in slug):
        raise LDHError(422, "invalid_slug", "Source slug must match ^[a-z0-9][a-z0-9_-]{1,62}$.")
    return slug


def create_source(
    conn: sqlite3.Connection,
    slug: str,
    display_name: str,
    description: str = "",
    *,
    actor_type: str = "owner",
    actor_id: str | None = None,
) -> dict[str, Any]:
    slug = validate_slug(slug)
    display_name = (display_name or "").strip()
    if not display_name or len(display_name) > 120:
        raise LDHError(422, "invalid_display_name", "display_name must be 1..120 characters.")
    now = iso_now()
    source_id = new_id("src", 8)
    with write_tx(conn):
        if conn.execute("SELECT id FROM source_apps WHERE slug = ?", (slug,)).fetchone() is not None:
            raise LDHError(409, "source_exists", "A source application with this slug already exists.")
        conn.execute(
            "INSERT INTO source_apps (id, slug, display_name, description, enabled, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 1, ?, ?)",
            (source_id, slug, display_name, (description or "")[:500], now, now),
        )
        audit.record(conn, "source.created", actor_type=actor_type, actor_id=actor_id, source_app_id=source_id, details={"slug": slug, "display_name": display_name})
    return get_source(conn, source_id)  # type: ignore[return-value]


def serialize_source(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    row = dict(row)
    return {
        "id": row["id"],
        "slug": row["slug"],
        "display_name": row["display_name"],
        "description": row["description"],
        "enabled": bool(row["enabled"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "disabled_at": row["disabled_at"],
    }


def get_source_row(conn: sqlite3.Connection, source_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM source_apps WHERE id = ?", (source_id,)).fetchone()
    return dict(row) if row else None


def get_source(conn: sqlite3.Connection, source_id: str) -> dict[str, Any] | None:
    row = get_source_row(conn, source_id)
    if row is None:
        return None
    return serialize_source(row)


def list_sources(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT s.*, "
        "(SELECT COUNT(*) FROM assets a WHERE a.source_app_id = s.id AND a.local_state != 'RECEIVING') AS asset_count, "
        "(SELECT MAX(a.received_at) FROM assets a WHERE a.source_app_id = s.id) AS last_ingestion_at "
        "FROM source_apps s ORDER BY s.created_at ASC"
    ).fetchall()
    sources: list[dict[str, Any]] = []
    for row in rows:
        item = serialize_source(row)
        item["asset_count"] = int(row["asset_count"] or 0)
        item["last_ingestion_at"] = row["last_ingestion_at"]
        credentials = conn.execute(
            "SELECT id, key_prefix, label, scopes, created_at, revoked_at, last_used_at FROM api_credentials "
            "WHERE source_app_id = ? ORDER BY created_at DESC",
            (row["id"],),
        ).fetchall()
        item["credentials"] = [dict(c) for c in credentials]
        item["active_credentials"] = sum(1 for c in item["credentials"] if c["revoked_at"] is None)
        sources.append(item)
    return sources


def create_credential(
    conn: sqlite3.Connection,
    source_id: str,
    *,
    label: str = "",
    actor_type: str = "owner",
    actor_id: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Create an API key. Returns (credential_metadata, raw_key). Raw key is never stored."""
    raw_key, prefix, key_hash = generate_api_key()
    credential_id = new_id("key", 8)
    now = iso_now()
    with write_tx(conn):
        source = conn.execute("SELECT * FROM source_apps WHERE id = ?", (source_id,)).fetchone()
        if source is None:
            raise LDHError(404, "source_not_found", "Source application not found.")
        conn.execute(
            "INSERT INTO api_credentials (id, source_app_id, key_prefix, key_hash, label, scopes, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'ingest', ?)",
            (credential_id, source_id, prefix, key_hash, (label or "")[:64], now),
        )
        audit.record(
            conn,
            "source.key_created",
            actor_type=actor_type,
            actor_id=actor_id,
            source_app_id=source_id,
            details={"credential_id": credential_id, "key_prefix": prefix, "label": (label or "")[:64]},
        )
    row = conn.execute(
        "SELECT id, key_prefix, label, scopes, created_at, revoked_at, last_used_at FROM api_credentials WHERE id = ?",
        (credential_id,),
    ).fetchone()
    return dict(row), raw_key


def revoke_credential(
    conn: sqlite3.Connection, source_id: str, credential_id: str, *, actor_type: str = "owner", actor_id: str | None = None
) -> dict[str, Any]:
    now = iso_now()
    with write_tx(conn):
        row = conn.execute(
            "SELECT * FROM api_credentials WHERE id = ? AND source_app_id = ?", (credential_id, source_id)
        ).fetchone()
        if row is None:
            raise LDHError(404, "credential_not_found", "API credential not found.")
        if row["revoked_at"] is None:
            conn.execute("UPDATE api_credentials SET revoked_at = ? WHERE id = ?", (now, credential_id))
            audit.record(
                conn,
                "source.key_revoked",
                actor_type=actor_type,
                actor_id=actor_id,
                source_app_id=source_id,
                details={"credential_id": credential_id, "key_prefix": row["key_prefix"]},
            )
    updated = conn.execute(
        "SELECT id, key_prefix, label, scopes, created_at, revoked_at, last_used_at FROM api_credentials WHERE id = ?",
        (credential_id,),
    ).fetchone()
    return dict(updated)


def set_source_enabled(
    conn: sqlite3.Connection,
    source_id: str,
    enabled: bool,
    *,
    actor_type: str = "owner",
    actor_id: str | None = None,
) -> dict[str, Any]:
    now = iso_now()
    with write_tx(conn):
        row = conn.execute("SELECT * FROM source_apps WHERE id = ?", (source_id,)).fetchone()
        if row is None:
            raise LDHError(404, "source_not_found", "Source application not found.")
        if bool(row["enabled"]) != enabled:
            conn.execute(
                "UPDATE source_apps SET enabled = ?, disabled_at = ?, updated_at = ? WHERE id = ?",
                (1 if enabled else 0, None if enabled else now, now, source_id),
            )
            audit.record(
                conn,
                "source.enabled" if enabled else "source.disabled",
                actor_type=actor_type,
                actor_id=actor_id,
                source_app_id=source_id,
                details={"slug": row["slug"]},
            )
    result = get_source(conn, source_id)
    assert result is not None
    return result


def authenticate_api_key(conn: sqlite3.Connection, raw_key: str) -> dict[str, Any]:
    """Validate an API key and return {source, credential}. Raises LDHError on failure."""
    from .security import parse_api_key, verify_api_key_hash

    prefix = parse_api_key(raw_key)
    if prefix is None:
        raise LDHError(401, "invalid_api_key", "Missing or invalid API key.", retryable=False, headers={"WWW-Authenticate": "Bearer"})
    row = conn.execute(
        "SELECT c.*, s.slug, s.display_name, s.enabled AS source_enabled, s.description AS source_description "
        "FROM api_credentials c JOIN source_apps s ON s.id = c.source_app_id WHERE c.key_prefix = ?",
        (prefix,),
    ).fetchone()
    if row is None or not verify_api_key_hash(raw_key.strip(), row["key_hash"]):
        raise LDHError(401, "invalid_api_key", "Missing or invalid API key.", retryable=False, headers={"WWW-Authenticate": "Bearer"})
    if row["revoked_at"] is not None:
        raise LDHError(401, "api_key_revoked", "This API key has been revoked.", retryable=False)
    if not row["source_enabled"]:
        raise LDHError(403, "source_disabled", "The source application for this API key is disabled.", retryable=False)
    if "ingest" not in (row["scopes"] or "").split():
        raise LDHError(403, "insufficient_scope", "This API key is not permitted to ingest assets.", retryable=False)
    conn.execute("UPDATE api_credentials SET last_used_at = ? WHERE id = ?", (iso_now(), row["id"]))
    source = {
        "id": row["source_app_id"],
        "slug": row["slug"],
        "display_name": row["display_name"],
        "description": row["source_description"],
        "enabled": bool(row["source_enabled"]),
    }
    credential = {"id": row["id"], "key_prefix": row["key_prefix"], "label": row["label"], "scopes": row["scopes"]}
    return {"source": source, "credential": credential}
