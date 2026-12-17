from __future__ import annotations

import json
import os
import shutil
import sqlite3
from typing import Any

from ..config import Settings
from ..db.connection import write_tx
from ..db.migrations import schema_version
from ..util import iso_now, parse_iso, utcnow
from . import asset_catalogue
from .object_store import ObjectStore

REMOTE_STATES_ORDER = (
    "NOT_CONFIGURED",
    "PENDING",
    "UPLOADING",
    "VERIFIED",
    "RETRY_WAIT",
    "FAILED",
    "MISSING",
    "CORRUPT",
)
WORKER_NAMES = ("maintenance", "drive")


def get_state(conn: sqlite3.Connection, key: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT value FROM system_state WHERE key = ?", (key,)).fetchone()
    if row is None:
        return None
    try:
        value = json.loads(row["value"])
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def set_state(conn: sqlite3.Connection, key: str, value: dict[str, Any]) -> None:
    now = iso_now()
    with write_tx(conn):
        conn.execute(
            "INSERT INTO system_state (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, json.dumps(value, ensure_ascii=False), now),
        )


def worker_heartbeat(conn: sqlite3.Connection, settings: Settings, name: str) -> dict[str, Any]:
    data = get_state(conn, f"worker:heartbeat:{name}")
    if data is None:
        return {"name": name, "present": False, "stale": True, "last_seen": None, "age_seconds": None}
    age: float | None = None
    try:
        age = max(0.0, (utcnow() - parse_iso(data["last_seen"])).total_seconds())
    except Exception:
        age = None
    stale = age is None or age > settings.worker_heartbeat_stale_seconds
    return {
        "name": name,
        "present": True,
        "stale": stale,
        "last_seen": data.get("last_seen"),
        "age_seconds": round(age, 1) if age is not None else None,
        "worker_id": data.get("worker_id"),
        "pid": data.get("pid"),
    }


def queue_counts(conn: sqlite3.Connection) -> dict[str, Any]:
    counts = {"PENDING": 0, "LEASED": 0, "DONE": 0, "FAILED": 0, "CANCELLED": 0}
    for row in conn.execute("SELECT state, COUNT(*) AS c FROM jobs GROUP BY state"):
        counts[row["state"]] = int(row["c"])
    by_type_failed = {
        row["job_type"]: int(row["c"])
        for row in conn.execute("SELECT job_type, COUNT(*) AS c FROM jobs WHERE state = 'FAILED' GROUP BY job_type")
    }
    drive_backlog = int(
        conn.execute(
            "SELECT COUNT(*) AS c FROM jobs WHERE job_type = 'drive_upload' AND state IN ('PENDING', 'LEASED')"
        ).fetchone()["c"]
    )
    counts["total"] = sum(counts.values())
    counts["failed_by_type"] = by_type_failed
    counts["drive_backlog"] = drive_backlog
    return counts


def backup_summary(settings: Settings) -> dict[str, Any]:
    """Summarize backups present in the default backups directory (never exposes host paths)."""
    backups_dir = settings.backups_dir
    latest: dict[str, Any] | None = None
    count = 0
    if backups_dir.is_dir():
        candidates = sorted(
            (
                p
                for p in backups_dir.iterdir()
                if p.is_dir() and p.name.startswith("ldh-backup-")
            ),
            key=lambda p: p.name,
            reverse=True,
        )
        count = len(candidates)
        for candidate in candidates:
            manifest_path = candidate / "manifest.json"
            if not manifest_path.is_file():
                continue
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(manifest, dict):
                continue
            latest = {
                "backup_name": candidate.name,
                "created_at": manifest.get("created_at"),
                "assets_count": manifest.get("assets_count"),
                "objects_count": len(manifest.get("objects") or []),
                "missing_objects": len(manifest.get("missing_objects") or []),
            }
            break
    return {"count": count, "latest": latest}


def storage_status(conn: sqlite3.Connection, settings: Settings, store: ObjectStore) -> dict[str, Any]:
    object_count, object_bytes = store.directory_stats(settings.objects_dir)
    staging_count, staging_bytes = store.directory_stats(settings.staging_dir)
    thumb_count, thumb_bytes = store.directory_stats(settings.thumbnails_dir)
    cache_count, cache_bytes = store.directory_stats(settings.remote_cache_dir)
    try:
        disk = shutil.disk_usage(settings.data_root)
        disk_info = {
            "total_bytes": disk.total,
            "used_bytes": disk.used,
            "free_bytes": disk.free,
            "min_free_bytes": settings.min_free_bytes,
            "low_space": disk.free < settings.min_free_bytes,
        }
    except OSError:  # pragma: no cover
        disk_info = {"total_bytes": None, "used_bytes": None, "free_bytes": None, "min_free_bytes": settings.min_free_bytes, "low_space": True}

    local_states = {state: 0 for state in ("READY", "MISSING", "CORRUPT")}
    for row in conn.execute(
        "SELECT local_state, COUNT(*) AS c FROM assets WHERE local_state != 'RECEIVING' GROUP BY local_state"
    ):
        local_states[row["local_state"]] = int(row["c"])
    remote_states = {state: 0 for state in REMOTE_STATES_ORDER}
    for row in conn.execute(
        "SELECT remote_state, COUNT(*) AS c FROM assets WHERE local_state != 'RECEIVING' GROUP BY remote_state"
    ):
        remote_states[row["remote_state"]] = int(row["c"])

    asset_count = int(conn.execute("SELECT COUNT(*) AS c FROM assets WHERE local_state != 'RECEIVING'").fetchone()["c"])
    total_asset_bytes = int(
        conn.execute("SELECT COALESCE(SUM(size_bytes), 0) AS s FROM assets WHERE local_state != 'RECEIVING'").fetchone()["s"]
    )
    return {
        "local": {
            "assets": asset_count,
            "asset_bytes": total_asset_bytes,
            "objects": {"count": object_count, "bytes": object_bytes},
            "by_state": local_states,
            "staging": {"count": staging_count, "bytes": staging_bytes},
            "cache": {
                "thumbnails": {"count": thumb_count, "bytes": thumb_bytes, "limit_bytes": settings.thumbnail_cache_bytes},
                "remote_media": {"count": cache_count, "bytes": cache_bytes, "limit_bytes": settings.remote_cache_bytes},
            },
            "disk": disk_info,
        },
        "remote": {
            "drive_enabled": settings.drive_enabled,
            "drive_configured": settings.drive_enabled and settings.drive_token_file.is_file(),
            "drive_root_folder_configured": bool(settings.drive_root_folder_id),
            "by_state": remote_states,
            "verified": remote_states["VERIFIED"],
        },
        "queue": queue_counts(conn),
        "workers": {name: worker_heartbeat(conn, settings, name) for name in WORKER_NAMES},
        "backups": backup_summary(settings),
    }


def overview(conn: sqlite3.Connection, settings: Settings, store: ObjectStore) -> dict[str, Any]:
    base = storage_status(conn, settings, store)
    recent = asset_catalogue.list_assets(conn, store, page=1, limit=8)["items"]
    type_rows = conn.execute(
        "SELECT asset_type, COUNT(*) AS count, COALESCE(SUM(size_bytes), 0) AS bytes FROM assets "
        "WHERE local_state != 'RECEIVING' GROUP BY asset_type ORDER BY count DESC, asset_type ASC LIMIT 20"
    ).fetchall()
    source_rows = conn.execute(
        "SELECT s.slug, s.display_name, s.enabled, "
        "(SELECT COUNT(*) FROM assets a WHERE a.source_app_id = s.id AND a.local_state != 'RECEIVING') AS asset_count, "
        "(SELECT MAX(a.received_at) FROM assets a WHERE a.source_app_id = s.id) AS last_ingestion_at "
        "FROM source_apps s ORDER BY s.created_at ASC"
    ).fetchall()
    local_ready = base["local"]["by_state"]["READY"]
    remote_verified = base["remote"]["verified"]
    attention = int(
        conn.execute(
            "SELECT COUNT(*) AS c FROM assets WHERE local_state != 'RECEIVING' AND "
            "(local_state IN ('MISSING', 'CORRUPT') OR remote_state IN ('FAILED', 'MISSING', 'CORRUPT'))"
        ).fetchone()["c"]
    )
    return {
        "totals": {
            "assets": base["local"]["assets"],
            "asset_bytes": base["local"]["asset_bytes"],
            "object_bytes": base["local"]["objects"]["bytes"],
            "sources": len(source_rows),
            "local_ready": local_ready,
            "remote_verified": remote_verified,
            "attention_required": attention,
        },
        "sources": [dict(r) | {"enabled": bool(r["enabled"])} for r in source_rows],
        "asset_types": [dict(r) for r in type_rows],
        "recent_assets": recent,
        "storage": base,
        "time": iso_now(),
    }


def readiness(conn: sqlite3.Connection, settings: Settings, store: ObjectStore) -> tuple[dict[str, Any], int]:
    checks: dict[str, Any] = {}
    # Database
    try:
        conn.execute("SELECT 1").fetchone()
        version = schema_version(conn)
        checks["database"] = {"ok": version > 0, "schema_version": version}
    except Exception as exc:  # pragma: no cover
        checks["database"] = {"ok": False, "error": type(exc).__name__}
    # Object store
    try:
        objects_dir = settings.objects_dir
        writable = objects_dir.is_dir() and os.access(objects_dir, os.W_OK)
        checks["object_store"] = {"ok": writable}
    except Exception:  # pragma: no cover
        checks["object_store"] = {"ok": False}
    # Disk headroom
    try:
        usage = shutil.disk_usage(settings.data_root)
        checks["disk"] = {
            "ok": usage.free >= settings.min_free_bytes,
            "free_bytes": usage.free,
            "min_free_bytes": settings.min_free_bytes,
        }
    except OSError:  # pragma: no cover
        checks["disk"] = {"ok": False, "free_bytes": None, "min_free_bytes": settings.min_free_bytes}
    # Workers
    workers = {name: worker_heartbeat(conn, settings, name) for name in WORKER_NAMES}
    required = {"maintenance": True, "drive": bool(settings.drive_enabled)}
    worker_checks = {}
    for name, info in workers.items():
        ok = (not info["stale"]) if required[name] else True
        worker_checks[name] = {**info, "required": required[name], "ok": ok}
    checks["workers"] = worker_checks

    critical_ok = bool(checks["database"]["ok"] and checks["object_store"]["ok"])
    degraded = critical_ok and (
        not checks["disk"]["ok"] or any(not w["ok"] for w in worker_checks.values())
    )
    if not critical_ok:
        status, http_status = "unavailable", 503
    elif degraded:
        status, http_status = "degraded", 200
    else:
        status, http_status = "ok", 200
    return {"status": status, "checks": checks, "time": iso_now()}, http_status
