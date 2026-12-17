from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any

from ..config import Settings
from ..db.connection import write_tx
from ..util import ASSET_ID_RE, iso_now
from . import audit
from .errors import LDHError
from .object_store import ObjectStore

logger = logging.getLogger(__name__)

LOCAL_STATES = ("READY", "MISSING", "CORRUPT")
REMOTE_STATES = (
    "NOT_CONFIGURED",
    "PENDING",
    "UPLOADING",
    "VERIFIED",
    "RETRY_WAIT",
    "FAILED",
    "MISSING",
    "CORRUPT",
)
MAX_PAGE_SIZE = 100


def _loads(text: str | None, default: Any) -> Any:
    try:
        value = json.loads(text) if text else default
    except (ValueError, TypeError):
        return default
    return value if isinstance(value, type(default)) else default


def escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def summary_state(local_state: str, local_available: bool, remote_state: str) -> str:
    local_ok = local_state == "READY" and local_available
    if local_ok and remote_state == "VERIFIED":
        return "LOCAL_AND_REMOTE"
    if local_ok:
        if remote_state in ("FAILED", "MISSING", "CORRUPT"):
            return "ATTENTION_REQUIRED"
        return "LOCAL_ONLY"
    if remote_state == "VERIFIED":
        return "REMOTE_ONLY"
    return "ATTENTION_REQUIRED"


def serialize_asset(
    row: sqlite3.Row | dict[str, Any],
    store: ObjectStore,
    *,
    detail: bool = False,
    locations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    row = dict(row)
    asset_id = row["asset_id"]
    sha256 = row["sha256"]
    local_available = row["local_state"] == "READY" and store.has_object(sha256)
    remote_verified = row["remote_state"] == "VERIFIED"
    thumbnail_state = row["thumbnail_state"]
    thumbnail_available = False
    if thumbnail_state == "READY":
        try:
            thumbnail_available = store.thumbnail_path(sha256).is_file()
        except Exception:
            thumbnail_available = False
    summary = summary_state(row["local_state"], local_available, row["remote_state"])
    item: dict[str, Any] = {
        "asset_id": asset_id,
        "source_app": row.get("source_slug", ""),
        "source_asset_id": row["source_asset_id"],
        "asset_type": row["asset_type"],
        "filename": row["filename"],
        "mime_type": row["mime_type"],
        "size_bytes": int(row["size_bytes"]),
        "sha256": sha256,
        "tags": _loads(row.get("tags_json"), []),
        "created_at": row["created_at"],
        "received_at": row["received_at"],
        "availability": {"local": local_available, "google_drive": remote_verified},
        "local_state": row["local_state"],
        "remote_state": row["remote_state"],
        "summary_state": summary,
        "thumbnail": {
            "state": thumbnail_state,
            "available": thumbnail_available,
            "url": f"/v1/assets/{asset_id}/thumbnail",
        },
        "urls": {
            "detail": f"/v1/assets/{asset_id}",
            "content": f"/v1/assets/{asset_id}/content",
            "download": f"/v1/assets/{asset_id}/content?download=1",
            "thumbnail": f"/v1/assets/{asset_id}/thumbnail",
        },
    }
    if detail:
        local_verified_at = None
        remote_verified_at = None
        for location in locations or []:
            if location["provider"] == "local" and location["state"] == "READY":
                local_verified_at = location["verified_at"]
            if location["provider"] == "google_drive" and location["state"] == "VERIFIED":
                remote_verified_at = location["verified_at"]
        item.update(
            {
                "source_record_id": row["source_record_id"],
                "source_url": row["source_url"],
                "source_created_at": row["source_created_at"],
                "metadata": _loads(row.get("metadata_json"), {}),
                "updated_at": row["updated_at"],
                "integrity": {
                    "sha256": sha256,
                    "local_verified_at": local_verified_at,
                    "remote_verified_at": remote_verified_at,
                },
                "locations": locations or [],
            }
        )
    return item


def _base_select() -> str:
    return "SELECT a.*, s.slug AS source_slug FROM assets a JOIN source_apps s ON s.id = a.source_app_id"


def get_asset_row(conn: sqlite3.Connection, asset_id: str, *, include_receiving: bool = False) -> dict[str, Any] | None:
    if not isinstance(asset_id, str) or not ASSET_ID_RE.match(asset_id):
        return None
    row = conn.execute(f"{_base_select()} WHERE a.asset_id = ?", (asset_id,)).fetchone()
    if row is None:
        return None
    item = dict(row)
    if item["local_state"] == "RECEIVING" and not include_receiving:
        return None
    return item


def get_locations(conn: sqlite3.Connection, asset_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT provider, state, size_bytes, sha256, md5, verified_at, last_checked_at, updated_at "
        "FROM asset_locations WHERE asset_id = ? ORDER BY provider ASC",
        (asset_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def get_asset_detail(conn: sqlite3.Connection, store: ObjectStore, asset_id: str) -> dict[str, Any] | None:
    row = get_asset_row(conn, asset_id)
    if row is None:
        return None
    locations = get_locations(conn, asset_id)
    return serialize_asset(row, store, detail=True, locations=locations)


def list_assets(
    conn: sqlite3.Connection,
    store: ObjectStore,
    *,
    page: int = 1,
    limit: int = 24,
    source_app: str | None = None,
    asset_type: str | None = None,
    tag: str | None = None,
    q: str | None = None,
    mime_type: str | None = None,
    mime_family: str | None = None,
    local_state: str | None = None,
    remote_state: str | None = None,
    summary: str | None = None,
    created_from: str | None = None,
    created_to: str | None = None,
    sort: str = "newest",
) -> dict[str, Any]:
    page = max(1, int(page))
    limit = max(1, min(MAX_PAGE_SIZE, int(limit)))
    clauses = ["a.local_state != 'RECEIVING'"]
    params: list[Any] = []
    if source_app:
        clauses.append("s.slug = ?")
        params.append(source_app)
    if asset_type:
        clauses.append("a.asset_type = ?")
        params.append(asset_type)
    if mime_type:
        clauses.append("a.mime_type = ?")
        params.append(mime_type)
    if mime_family:
        family = mime_family.strip().lower()
        csv_clause = (
            "(a.mime_type IN ('text/csv', 'application/csv', 'text/x-csv', 'application/vnd.ms-excel') "
            "OR lower(a.filename) LIKE '%.csv')"
        )
        json_clause = (
            "(a.mime_type IN ('application/json', 'text/json', 'application/x-json') "
            "OR lower(a.filename) LIKE '%.json')"
        )
        family_clauses = {
            "csv": csv_clause,
            "json": json_clause,
            "exports": f"({csv_clause} OR {json_clause})",
            "image": "a.mime_type LIKE 'image/%'",
            "video": "a.mime_type LIKE 'video/%'",
            "pdf": "a.mime_type = 'application/pdf'",
            "text": "a.mime_type LIKE 'text/%'",
        }
        if family not in family_clauses:
            raise LDHError(
                422,
                "invalid_filter",
                "Unsupported mime_family filter.",
                details={"allowed": sorted(family_clauses)},
            )
        clauses.append(family_clauses[family])
    if tag:
        clauses.append("EXISTS (SELECT 1 FROM json_each(a.tags_json) je WHERE je.value = ?)")
        params.append(tag)
    if q:
        needle = f"%{escape_like(q.strip()[:200])}%"
        clauses.append(
            "(a.filename LIKE ? ESCAPE '\\' OR a.asset_id LIKE ? ESCAPE '\\' "
            "OR a.source_asset_id LIKE ? ESCAPE '\\' OR COALESCE(a.source_record_id, '') LIKE ? ESCAPE '\\')"
        )
        params.extend([needle, needle, needle, needle])
    if local_state:
        if local_state not in LOCAL_STATES:
            raise LDHError(422, "invalid_filter", "Unsupported local_state filter.", details={"allowed": list(LOCAL_STATES)})
        clauses.append("a.local_state = ?")
        params.append(local_state)
    if remote_state:
        if remote_state not in REMOTE_STATES:
            raise LDHError(422, "invalid_filter", "Unsupported remote_state filter.", details={"allowed": list(REMOTE_STATES)})
        clauses.append("a.remote_state = ?")
        params.append(remote_state)
    if summary:
        if summary not in ("LOCAL_ONLY", "LOCAL_AND_REMOTE", "REMOTE_ONLY", "ATTENTION_REQUIRED"):
            raise LDHError(422, "invalid_filter", "Unsupported summary filter.")
        if summary == "LOCAL_ONLY":
            clauses.append("a.remote_state NOT IN ('VERIFIED', 'FAILED', 'MISSING', 'CORRUPT')")
        elif summary == "LOCAL_AND_REMOTE":
            clauses.append("a.remote_state = 'VERIFIED'")
        elif summary == "REMOTE_ONLY":
            clauses.append("a.remote_state = 'VERIFIED' AND a.local_state != 'READY'")
        else:
            clauses.append(
                "(a.local_state IN ('MISSING', 'CORRUPT') OR a.remote_state IN ('FAILED', 'MISSING', 'CORRUPT'))"
            )
    if created_from:
        clauses.append("a.created_at >= ?")
        params.append(created_from)
    if created_to:
        clauses.append("a.created_at <= ?")
        params.append(created_to)

    where = " AND ".join(clauses)
    total = int(conn.execute(f"SELECT COUNT(*) AS c FROM assets a JOIN source_apps s ON s.id = a.source_app_id WHERE {where}", params).fetchone()["c"])
    order = "a.created_at ASC, a.asset_id ASC" if sort == "oldest" else "a.created_at DESC, a.asset_id DESC"
    rows = conn.execute(
        f"{_base_select()} WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
        (*params, limit, (page - 1) * limit),
    ).fetchall()
    items = [serialize_asset(row, store) for row in rows]
    pages = (total + limit - 1) // limit if total else 0
    return {
        "items": items,
        "page": page,
        "limit": limit,
        "total": total,
        "pages": pages,
        "has_next": page < pages,
    }


# ---------------------------------------------------------------------------
# Integrity verification
# ---------------------------------------------------------------------------
def _audit_integrity(
    conn: sqlite3.Connection,
    asset_id: str,
    previous: str,
    new: str,
    *,
    expected_sha256: str,
    actual_sha256: str | None,
    expected_size: int,
    actual_size: int | None,
    actor_type: str,
    actor_id: str | None,
    ip: str | None,
) -> None:
    audit.record(
        conn,
        "asset.verified",
        actor_type=actor_type,
        actor_id=actor_id,
        asset_id=asset_id,
        ip=ip,
        details={
            "previous_state": previous,
            "state": new,
            "expected_sha256": expected_sha256,
            "actual_sha256": actual_sha256,
            "expected_size": expected_size,
            "actual_size": actual_size,
            "changed": previous != new,
        },
    )


def verify_asset_local(
    conn: sqlite3.Connection,
    settings: Settings,
    store: ObjectStore,
    asset_id: str,
    *,
    actor_type: str,
    actor_id: str | None,
    ip: str | None = None,
    audit_unchanged: bool = True,
) -> dict[str, Any]:
    row = get_asset_row(conn, asset_id)
    if row is None:
        raise LDHError(404, "asset_not_found", "Asset not found.", retryable=False)
    expected_sha = row["sha256"]
    expected_size = int(row["size_bytes"])
    check = store.verify_object(expected_sha, expected_size)
    new_state = check.state
    previous = row["local_state"]
    now = iso_now()
    with write_tx(conn):
        current = conn.execute("SELECT local_state FROM assets WHERE asset_id = ?", (asset_id,)).fetchone()
        if current is None:
            raise LDHError(404, "asset_not_found", "Asset not found.", retryable=False)
        conn.execute(
            "UPDATE assets SET local_state = ?, updated_at = ? WHERE asset_id = ?",
            (new_state, now, asset_id),
        )
        existing_location = conn.execute(
            "SELECT id FROM asset_locations WHERE asset_id = ? AND provider = 'local'", (asset_id,)
        ).fetchone()
        if existing_location is not None:
            conn.execute(
                "UPDATE asset_locations SET state = ?, size_bytes = ?, sha256 = ?, "
                "verified_at = CASE WHEN ? = 'READY' THEN ? ELSE verified_at END, "
                "last_checked_at = ?, updated_at = ? WHERE asset_id = ? AND provider = 'local'",
                (new_state, check.actual_size, expected_sha, new_state, now, now, now, asset_id),
            )
        elif new_state == "READY":
            conn.execute(
                "INSERT INTO asset_locations (asset_id, provider, locator, state, size_bytes, sha256, verified_at, "
                "last_checked_at, created_at, updated_at) VALUES (?, 'local', ?, 'READY', ?, ?, ?, ?, ?, ?)",
                (asset_id, expected_sha, expected_size, expected_sha, now, now, now, now),
            )
        if audit_unchanged or previous != new_state:
            _audit_integrity(
                conn,
                asset_id,
                previous,
                new_state,
                expected_sha256=expected_sha,
                actual_sha256=check.actual_sha256,
                expected_size=expected_size,
                actual_size=check.actual_size,
                actor_type=actor_type,
                actor_id=actor_id,
                ip=ip,
            )
    return {
        "asset_id": asset_id,
        "state": new_state,
        "previous_state": previous,
        "expected_sha256": expected_sha,
        "actual_sha256": check.actual_sha256,
        "expected_size_bytes": expected_size,
        "actual_size_bytes": check.actual_size,
        "checked_at": now,
    }


def verify_all_local(
    conn: sqlite3.Connection,
    settings: Settings,
    store: ObjectStore,
    *,
    actor_type: str = "system",
    actor_id: str | None = "cli",
) -> dict[str, Any]:
    rows = conn.execute("SELECT asset_id FROM assets WHERE local_state != 'RECEIVING' ORDER BY created_at ASC").fetchall()
    counts = {"READY": 0, "MISSING": 0, "CORRUPT": 0}
    issues: list[dict[str, Any]] = []
    for row in rows:
        result = verify_asset_local(
            conn,
            settings,
            store,
            row["asset_id"],
            actor_type=actor_type,
            actor_id=actor_id,
            audit_unchanged=False,
        )
        counts[result["state"]] += 1
        if result["state"] != "READY":
            issues.append(
                {
                    "asset_id": row["asset_id"],
                    "state": result["state"],
                    "expected_sha256": result["expected_sha256"],
                    "actual_sha256": result["actual_sha256"],
                }
            )
    summary = {"checked": len(rows), "ready": counts["READY"], "missing": counts["MISSING"], "corrupt": counts["CORRUPT"], "issues": issues, "checked_at": iso_now()}
    audit.record(
        conn,
        "maintenance.integrity_scan",
        actor_type=actor_type,
        actor_id=actor_id,
        details={"checked": summary["checked"], "ready": summary["ready"], "missing": summary["missing"], "corrupt": summary["corrupt"]},
    )
    return summary


def reconcile_local_presence(conn: sqlite3.Connection, settings: Settings, store: ObjectStore) -> int:
    """Cheap startup check: flag READY assets whose object files vanished, re-detect restored files."""
    rows = conn.execute(
        "SELECT asset_id, sha256, size_bytes, local_state FROM assets WHERE local_state IN ('READY', 'MISSING')"
    ).fetchall()
    now = iso_now()
    changes = 0
    for row in rows:
        exists = store.has_object(row["sha256"])
        if row["local_state"] == "READY" and not exists:
            new_state = "MISSING"
        elif row["local_state"] == "MISSING" and exists:
            check = store.verify_object(row["sha256"], int(row["size_bytes"]))
            new_state = check.state if check.state != "MISSING" else "MISSING"
        else:
            continue
        if new_state == row["local_state"]:
            continue
        with write_tx(conn):
            current = conn.execute("SELECT local_state FROM assets WHERE asset_id = ?", (row["asset_id"],)).fetchone()
            if current is None or current["local_state"] != row["local_state"]:
                continue
            conn.execute("UPDATE assets SET local_state = ?, updated_at = ? WHERE asset_id = ?", (new_state, now, row["asset_id"]))
            conn.execute(
                "UPDATE asset_locations SET state = ?, last_checked_at = ?, updated_at = ? "
                "WHERE asset_id = ? AND provider = 'local'",
                (new_state, now, now, row["asset_id"]),
            )
            audit.record(
                conn,
                "asset.local_state_changed",
                actor_type="system",
                actor_id="reconciliation",
                asset_id=row["asset_id"],
                details={"previous_state": row["local_state"], "state": new_state},
            )
            changes += 1
    return changes
