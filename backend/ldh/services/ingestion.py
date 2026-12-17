from __future__ import annotations

import asyncio
import errno
import hashlib
import logging
import os
import secrets
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, AsyncIterator

from starlette.requests import ClientDisconnect

from ..config import Settings
from ..db.connection import write_tx
from ..models.ingestion import AssetManifest
from ..util import iso_now, new_id, to_iso, utcnow
from . import audit, jobs
from .errors import LDHError, StorageError
from .object_store import ObjectStore
from .security import THUMBNAILABLE_MIMES

logger = logging.getLogger(__name__)

UPLOAD_ACTIVE_STATES = ("RECEIVING", "UPLOADING")


# ---------------------------------------------------------------------------
# Response shaping
# ---------------------------------------------------------------------------
def build_ingestion_response(
    asset: sqlite3.Row | dict[str, Any],
    upload: sqlite3.Row | dict[str, Any],
    *,
    existing: bool,
    source_slug: str,
) -> dict[str, Any]:
    asset = dict(asset)
    upload = dict(upload)
    is_ready = asset["local_state"] == "READY"
    state = "READY" if is_ready else upload["state"]
    payload: dict[str, Any] = {
        "asset_id": asset["asset_id"],
        "upload_id": upload["upload_id"],
        "state": state,
        "existing": existing,
        "upload_url": f"/v1/ingestions/{upload['upload_id']}/content",
        "complete_url": f"/v1/ingestions/{upload['upload_id']}/complete",
        "asset": {
            "asset_id": asset["asset_id"],
            "source_app": source_slug,
            "source_asset_id": asset["source_asset_id"],
            "asset_type": asset["asset_type"],
            "filename": asset["filename"],
            "mime_type": asset["mime_type"],
            "size_bytes": int(asset["size_bytes"]),
            "sha256": asset["sha256"],
            "local_state": asset["local_state"],
            "remote_state": asset["remote_state"],
        },
    }
    if upload.get("error_code"):
        payload["error"] = {"code": upload["error_code"], "message": upload.get("error_message") or ""}
    else:
        payload["error"] = None
    return payload


def _source_slug(conn: sqlite3.Connection, source_app_id: str) -> str:
    row = conn.execute("SELECT slug FROM source_apps WHERE id = ?", (source_app_id,)).fetchone()
    return row["slug"] if row else "unknown"


def _insert_upload(
    conn: sqlite3.Connection,
    settings: Settings,
    asset: sqlite3.Row | dict[str, Any],
    manifest: AssetManifest,
    now_dt: datetime,
) -> sqlite3.Row:
    upload_id = new_id("upl", 16)
    staging_name = f"{secrets.token_hex(16)}.part"
    now = to_iso(now_dt)
    expires_at = to_iso(now_dt + timedelta(hours=settings.upload_expiry_hours))
    conn.execute(
        "INSERT INTO ingestion_uploads (upload_id, asset_id, source_app_id, expected_size, expected_sha256, state, "
        "staging_name, created_at, updated_at, expires_at) VALUES (?, ?, ?, ?, ?, 'RECEIVING', ?, ?, ?, ?)",
        (
            upload_id,
            asset["asset_id"],
            asset["source_app_id"],
            manifest.size_bytes,
            manifest.sha256,
            staging_name,
            now,
            now,
            expires_at,
        ),
    )
    return conn.execute("SELECT * FROM ingestion_uploads WHERE upload_id = ?", (upload_id,)).fetchone()


# ---------------------------------------------------------------------------
# Stage 1 — manifest / create ingestion
# ---------------------------------------------------------------------------
def create_ingestion(
    conn: sqlite3.Connection,
    settings: Settings,
    source_app: sqlite3.Row | dict[str, Any],
    manifest: AssetManifest,
    *,
    ip: str | None = None,
) -> tuple[dict[str, Any], int]:
    source_app = dict(source_app)
    if manifest.source_app is not None and manifest.source_app != source_app["slug"]:
        raise LDHError(
            403,
            "source_app_mismatch",
            "The manifest source_app does not match the API key's registered application.",
            retryable=False,
        )
    if manifest.size_bytes > settings.max_upload_bytes:
        raise LDHError(
            413,
            "payload_too_large",
            f"Declared size exceeds the configured maximum of {settings.max_upload_bytes} bytes.",
            retryable=False,
        )
    # Metadata bounds
    from ..util import dumps_canonical, json_depth

    metadata_json = dumps_canonical(manifest.metadata)
    if len(metadata_json.encode("utf-8")) > settings.max_metadata_bytes:
        raise LDHError(
            422,
            "metadata_too_large",
            f"Metadata exceeds the maximum of {settings.max_metadata_bytes} bytes.",
            retryable=False,
        )
    if json_depth(manifest.metadata) > settings.max_metadata_depth:
        raise LDHError(
            422,
            "metadata_too_deep",
            f"Metadata exceeds the maximum nesting depth of {settings.max_metadata_depth}.",
            retryable=False,
        )

    now_dt = utcnow()
    now = to_iso(now_dt)
    result: tuple[dict[str, Any], int] | None = None
    conflict: dict[str, Any] | None = None

    with write_tx(conn):
        existing = conn.execute(
            "SELECT * FROM assets WHERE source_app_id = ? AND source_asset_id = ?",
            (source_app["id"], manifest.source_asset_id),
        ).fetchone()
        if existing is not None:
            existing = dict(existing)
            if (existing["sha256"] != manifest.sha256 or int(existing["size_bytes"]) != manifest.size_bytes) and existing["local_state"] != "RECEIVING":
                # Finalized assets are immutable: a different manifest for the same key is a conflict.
                conflict = existing
            elif existing["local_state"] == "RECEIVING" and (
                existing["sha256"] != manifest.sha256 or int(existing["size_bytes"]) != manifest.size_bytes
            ):
                # The previous attempt never produced a verified local copy (e.g. its upload failed
                # verification). Allow the producer to correct the manifest for the placeholder asset
                # and supersede any abandoned upload attempt.
                conn.execute(
                    "UPDATE ingestion_uploads SET state = 'FAILED', error_code = 'superseded', "
                    "error_message = 'Superseded by a corrected manifest for the same source_asset_id.', "
                    "updated_at = ? WHERE asset_id = ? AND state IN ('RECEIVING', 'UPLOADING')",
                    (now, existing["asset_id"]),
                )
                updated = dict(existing)
                updated.update(
                    {
                        "source_record_id": manifest.source_record_id,
                        "asset_type": manifest.asset_type,
                        "filename": manifest.filename,
                        "mime_type": manifest.mime_type,
                        "size_bytes": manifest.size_bytes,
                        "sha256": manifest.sha256,
                        "tags_json": dumps_canonical(manifest.tags),
                        "metadata_json": metadata_json,
                        "source_url": manifest.source_url,
                        "source_created_at": manifest.created_at,
                        "updated_at": now,
                    }
                )
                conn.execute(
                    "UPDATE assets SET source_record_id = ?, asset_type = ?, filename = ?, mime_type = ?, "
                    "size_bytes = ?, sha256 = ?, tags_json = ?, metadata_json = ?, source_url = ?, "
                    "source_created_at = ?, updated_at = ? WHERE asset_id = ? AND local_state = 'RECEIVING'",
                    (
                        updated["source_record_id"],
                        updated["asset_type"],
                        updated["filename"],
                        updated["mime_type"],
                        updated["size_bytes"],
                        updated["sha256"],
                        updated["tags_json"],
                        updated["metadata_json"],
                        updated["source_url"],
                        updated["source_created_at"],
                        now,
                        existing["asset_id"],
                    ),
                )
                audit.record(
                    conn,
                    "ingestion.manifest_corrected",
                    actor_type="source_app",
                    actor_id=source_app["slug"],
                    asset_id=existing["asset_id"],
                    source_app_id=source_app["id"],
                    ip=ip,
                    details={
                        "source_asset_id": manifest.source_asset_id,
                        "previous_sha256": existing["sha256"],
                        "previous_size_bytes": existing["size_bytes"],
                        "sha256": manifest.sha256,
                        "size_bytes": manifest.size_bytes,
                    },
                )
                upload = _insert_upload(conn, settings, updated, manifest, now_dt)
                payload = build_ingestion_response(updated, upload, existing=True, source_slug=source_app["slug"])
                result = (payload, 200)
            elif existing["local_state"] == "READY":
                upload = conn.execute(
                    "SELECT * FROM ingestion_uploads WHERE asset_id = ? AND state = 'FINALIZED' "
                    "ORDER BY finalized_at DESC LIMIT 1",
                    (existing["asset_id"],),
                ).fetchone()
                payload = build_ingestion_response(existing, upload, existing=True, source_slug=source_app["slug"])
                result = (payload, 200)
            else:
                active = conn.execute(
                    "SELECT * FROM ingestion_uploads WHERE asset_id = ? AND state IN ('RECEIVING', 'UPLOADING') "
                    "ORDER BY created_at DESC LIMIT 1",
                    (existing["asset_id"],),
                ).fetchone()
                if active is None:
                    active = _insert_upload(conn, settings, existing, manifest, now_dt)
                payload = build_ingestion_response(existing, active, existing=True, source_slug=source_app["slug"])
                result = (payload, 200)
        else:
            asset_id = new_id("ldh", 12)
            remote_state = "PENDING" if settings.drive_enabled else "NOT_CONFIGURED"
            conn.execute(
                "INSERT INTO assets (asset_id, source_app_id, source_asset_id, source_record_id, asset_type, filename, "
                "mime_type, size_bytes, sha256, tags_json, metadata_json, source_url, source_created_at, local_state, "
                "remote_state, thumbnail_state, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'RECEIVING', ?, 'PENDING', ?, ?)",
                (
                    asset_id,
                    source_app["id"],
                    manifest.source_asset_id,
                    manifest.source_record_id,
                    manifest.asset_type,
                    manifest.filename,
                    manifest.mime_type,
                    manifest.size_bytes,
                    manifest.sha256,
                    dumps_canonical(manifest.tags),
                    metadata_json,
                    manifest.source_url,
                    manifest.created_at,
                    remote_state,
                    now,
                    now,
                ),
            )
            asset = conn.execute("SELECT * FROM assets WHERE asset_id = ?", (asset_id,)).fetchone()
            upload = _insert_upload(conn, settings, asset, manifest, now_dt)
            audit.record(
                conn,
                "ingestion.created",
                actor_type="source_app",
                actor_id=source_app["slug"],
                asset_id=asset_id,
                source_app_id=source_app["id"],
                ip=ip,
                details={
                    "upload_id": upload["upload_id"],
                    "source_asset_id": manifest.source_asset_id,
                    "asset_type": manifest.asset_type,
                    "filename": manifest.filename,
                    "size_bytes": manifest.size_bytes,
                    "sha256": manifest.sha256,
                },
            )
            payload = build_ingestion_response(asset, upload, existing=False, source_slug=source_app["slug"])
            result = (payload, 201)

    if conflict is not None:
        audit.record(
            conn,
            "ingestion.idempotency_conflict",
            actor_type="source_app",
            actor_id=source_app["slug"],
            asset_id=conflict["asset_id"],
            source_app_id=source_app["id"],
            ip=ip,
            details={
                "source_asset_id": manifest.source_asset_id,
                "existing_sha256": conflict["sha256"],
                "requested_sha256": manifest.sha256,
                "existing_size_bytes": conflict["size_bytes"],
                "requested_size_bytes": manifest.size_bytes,
            },
        )
        raise LDHError(
            409,
            "idempotency_conflict",
            "This source_asset_id is already registered with a different checksum or size.",
            retryable=False,
            details={
                "asset_id": conflict["asset_id"],
                "existing_sha256": conflict["sha256"],
                "existing_size_bytes": conflict["size_bytes"],
            },
        )
    assert result is not None
    return result


# ---------------------------------------------------------------------------
# Stage 2 — content upload
# ---------------------------------------------------------------------------
def _get_upload_with_asset(conn: sqlite3.Connection, upload_id: str) -> tuple[sqlite3.Row | None, sqlite3.Row | None]:
    upload = conn.execute("SELECT * FROM ingestion_uploads WHERE upload_id = ?", (upload_id,)).fetchone()
    if upload is None:
        return None, None
    asset = conn.execute("SELECT * FROM assets WHERE asset_id = ?", (upload["asset_id"],)).fetchone()
    return upload, asset


def _claim_upload(
    conn: sqlite3.Connection,
    settings: Settings,
    source_app: dict[str, Any],
    upload_id: str,
    now_dt: datetime,
) -> tuple[str, sqlite3.Row, sqlite3.Row]:
    """Return (mode, upload, asset) where mode is FINALIZED or WRITE."""
    now = to_iso(now_dt)
    lease_cutoff = to_iso(now_dt - timedelta(seconds=settings.upload_lease_seconds))
    with write_tx(conn):
        upload, asset = _get_upload_with_asset(conn, upload_id)
        if upload is None or asset is None or upload["source_app_id"] != source_app["id"]:
            raise LDHError(404, "upload_not_found", "Upload not found.", retryable=False)
        if upload["state"] == "FINALIZED" or asset["local_state"] == "READY":
            return "FINALIZED", upload, asset
        if upload["state"] in ("FAILED", "EXPIRED"):
            raise LDHError(
                409,
                "upload_not_active",
                "This upload attempt is no longer active. Create a new ingestion with POST /v1/ingestions.",
                retryable=False,
                details={
                    "upload_id": upload_id,
                    "asset_id": asset["asset_id"],
                    "state": upload["state"],
                    "error_code": upload["error_code"],
                },
            )
        if upload["state"] == "UPLOADING" and upload["updated_at"] > lease_cutoff:
            raise LDHError(
                409,
                "upload_in_progress",
                "An upload for this ingestion is already in progress.",
                retryable=True,
                headers={"Retry-After": "5"},
            )
        staging_name = upload["staging_name"]
        if not staging_name:
            staging_name = f"{secrets.token_hex(16)}.part"
        conn.execute(
            "UPDATE ingestion_uploads SET state = 'UPLOADING', staging_name = ?, updated_at = ? WHERE upload_id = ?",
            (staging_name, now, upload_id),
        )
        upload, asset = _get_upload_with_asset(conn, upload_id)
        assert upload is not None and asset is not None
        return "WRITE", upload, asset


def _mark_upload_failed(
    conn: sqlite3.Connection,
    upload_id: str,
    *,
    code: str,
    message: str,
    bytes_received: int,
    sha256_received: str | None,
    actor_type: str = "source_app",
    actor_id: str | None = None,
    source_app_id: str | None = None,
    asset_id: str | None = None,
    ip: str | None = None,
) -> None:
    now = iso_now()
    with write_tx(conn):
        conn.execute(
            "UPDATE ingestion_uploads SET state = 'FAILED', error_code = ?, error_message = ?, bytes_received = ?, "
            "sha256_received = ?, updated_at = ? WHERE upload_id = ? AND state != 'FINALIZED'",
            (code, message[:500], bytes_received, sha256_received, now, upload_id),
        )
        audit.record(
            conn,
            "ingestion.failed",
            actor_type=actor_type,
            actor_id=actor_id,
            asset_id=asset_id,
            source_app_id=source_app_id,
            ip=ip,
            details={"upload_id": upload_id, "error_code": code, "bytes_received": bytes_received},
        )


def _reset_upload_to_receiving(conn: sqlite3.Connection, upload_id: str, *, error_code: str) -> None:
    now = iso_now()
    new_staging = f"{secrets.token_hex(16)}.part"
    with write_tx(conn):
        conn.execute(
            "UPDATE ingestion_uploads SET state = 'RECEIVING', staging_name = ?, bytes_received = 0, "
            "sha256_received = NULL, error_code = ?, updated_at = ? WHERE upload_id = ? AND state = 'UPLOADING'",
            (new_staging, error_code, now, upload_id),
        )


async def receive_upload_content(
    conn: sqlite3.Connection,
    settings: Settings,
    source_app: sqlite3.Row | dict[str, Any],
    upload_id: str,
    chunks: AsyncIterator[bytes],
    *,
    ip: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Stream request bytes into staging, verify, and atomically finalize."""
    source_app = dict(source_app)
    store = ObjectStore(settings)
    now_dt = utcnow()
    mode, upload, asset = _claim_upload(conn, settings, source_app, upload_id, now_dt)
    if mode == "FINALIZED":
        return (
            build_ingestion_response(asset, upload, existing=True, source_slug=source_app["slug"]),
            200,
        )

    upload_id = upload["upload_id"]
    asset_id = asset["asset_id"]
    expected_size = int(upload["expected_size"])
    expected_sha = upload["expected_sha256"]
    staging_path = store.staging_path(upload["staging_name"])
    max_bytes = settings.max_upload_bytes

    digest = hashlib.sha256()
    received = 0
    started = time.monotonic()
    failure: tuple[int, str, str, bool] | None = None

    try:
        staging_path.parent.mkdir(parents=True, exist_ok=True)
        if staging_path.is_symlink():
            staging_path.unlink()
        with open(staging_path, "wb") as handle:
            async for chunk in chunks:
                if not chunk:
                    continue
                received += len(chunk)
                if received > expected_size:
                    failure = (422, "size_mismatch", "Upload exceeds the size declared in the manifest.", False)
                    break
                if received > max_bytes:
                    failure = (413, "payload_too_large", "Upload exceeds the configured maximum size.", False)
                    break
                handle.write(chunk)
                digest.update(chunk)
            if failure is None:
                handle.flush()
                os.fsync(handle.fileno())
    except ClientDisconnect:
        store.remove_file(staging_path, allowed_root=settings.staging_dir)
        _reset_upload_to_receiving(conn, upload_id, error_code="upload_interrupted")
        audit.record(
            conn,
            "ingestion.interrupted",
            actor_type="source_app",
            actor_id=source_app["slug"],
            asset_id=asset_id,
            source_app_id=source_app["id"],
            ip=ip,
            details={"upload_id": upload_id, "bytes_received": received},
        )
        raise LDHError(408, "upload_interrupted", "The upload was interrupted; retry the same upload.", retryable=True)
    except asyncio.CancelledError:
        store.remove_file(staging_path, allowed_root=settings.staging_dir)
        raise
    except OSError as exc:
        store.remove_file(staging_path, allowed_root=settings.staging_dir)
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            code, message, status, retryable = (
                "storage_full",
                "Local storage is full; the upload was not stored.",
                507,
                True,
            )
        elif exc.errno in (errno.EACCES, errno.EPERM):
            code, message, status, retryable = (
                "storage_permission_denied",
                "Local storage is not writable.",
                500,
                False,
            )
        else:
            logger.exception("unexpected storage error during upload")
            code, message, status, retryable = ("storage_error", "Local storage operation failed.", 500, True)
        _mark_upload_failed(
            conn,
            upload_id,
            code=code,
            message=message,
            bytes_received=received,
            sha256_received=None,
            actor_id=source_app["slug"],
            source_app_id=source_app["id"],
            asset_id=asset_id,
            ip=ip,
        )
        raise LDHError(status, code, message, retryable=retryable, details={"upload_id": upload_id})

    actual_sha = digest.hexdigest()

    if failure is not None:
        status, code, message, retryable = failure
        store.remove_file(staging_path, allowed_root=settings.staging_dir)
        _mark_upload_failed(
            conn,
            upload_id,
            code=code,
            message=message,
            bytes_received=received,
            sha256_received=actual_sha,
            actor_id=source_app["slug"],
            source_app_id=source_app["id"],
            asset_id=asset_id,
            ip=ip,
        )
        raise LDHError(status, code, message, retryable=retryable, details={"upload_id": upload_id})

    if received != expected_size:
        message = f"Received {received} bytes but the manifest declared {expected_size} bytes."
        store.remove_file(staging_path, allowed_root=settings.staging_dir)
        _mark_upload_failed(
            conn,
            upload_id,
            code="size_mismatch",
            message=message,
            bytes_received=received,
            sha256_received=actual_sha,
            actor_id=source_app["slug"],
            source_app_id=source_app["id"],
            asset_id=asset_id,
            ip=ip,
        )
        raise LDHError(
            422,
            "size_mismatch",
            message,
            retryable=False,
            details={"upload_id": upload_id, "expected_size_bytes": expected_size, "received_size_bytes": received},
        )

    if actual_sha != expected_sha:
        message = "SHA-256 of the uploaded bytes does not match the manifest."
        store.remove_file(staging_path, allowed_root=settings.staging_dir)
        _mark_upload_failed(
            conn,
            upload_id,
            code="checksum_mismatch",
            message=message,
            bytes_received=received,
            sha256_received=actual_sha,
            actor_id=source_app["slug"],
            source_app_id=source_app["id"],
            asset_id=asset_id,
            ip=ip,
        )
        raise LDHError(
            422,
            "checksum_mismatch",
            message,
            retryable=False,
            details={"upload_id": upload_id, "expected_sha256": expected_sha, "actual_sha256": actual_sha},
        )

    try:
        new_object = store.commit_staging(staging_path, expected_sha, expected_size)
    except StorageError as exc:
        store.remove_file(staging_path, allowed_root=settings.staging_dir)
        _mark_upload_failed(
            conn,
            upload_id,
            code=exc.code,
            message=exc.message,
            bytes_received=received,
            sha256_received=actual_sha,
            actor_id=source_app["slug"],
            source_app_id=source_app["id"],
            asset_id=asset_id,
            ip=ip,
        )
        status = 507 if exc.code == "storage_full" else 500
        raise LDHError(status, exc.code, exc.message, retryable=exc.retryable, details={"upload_id": upload_id})

    payload = finalize_upload(
        conn,
        settings,
        upload_id,
        sha256=expected_sha,
        size=expected_size,
        deduplicated=not new_object,
        recovered=False,
        actor_type="source_app",
        actor_id=source_app["slug"],
        source_app_id=source_app["id"],
        ip=ip,
    )
    logger.info(
        "ingestion finalized",
        extra={
            "asset_id": payload["asset_id"],
            "upload_id": upload_id,
            "size_bytes": expected_size,
            "deduplicated": not new_object,
            "duration_ms": int((time.monotonic() - started) * 1000),
        },
    )
    return payload, 200


def finalize_upload(
    conn: sqlite3.Connection,
    settings: Settings,
    upload_id: str,
    *,
    sha256: str,
    size: int,
    deduplicated: bool,
    recovered: bool,
    actor_type: str,
    actor_id: str | None,
    source_app_id: str | None,
    ip: str | None,
) -> dict[str, Any]:
    """Mark a verified object as the finalized local copy of an asset (transactional)."""
    with write_tx(conn):
        upload, asset = _get_upload_with_asset(conn, upload_id)
        if upload is None or asset is None:
            raise LDHError(404, "upload_not_found", "Upload not found.", retryable=False)
        slug = _source_slug(conn, upload["source_app_id"])
        if upload["state"] == "FINALIZED" and asset["local_state"] == "READY":
            return build_ingestion_response(asset, upload, existing=True, source_slug=slug)

        now = iso_now()
        conn.execute(
            "UPDATE ingestion_uploads SET state = 'FINALIZED', bytes_received = ?, sha256_received = ?, "
            "error_code = NULL, error_message = NULL, finalized_at = ?, updated_at = ?, staging_name = NULL "
            "WHERE upload_id = ?",
            (size, sha256, now, now, upload_id),
        )
        thumb_state = "PENDING" if asset["mime_type"] in THUMBNAILABLE_MIMES else "UNAVAILABLE"
        conn.execute(
            "UPDATE assets SET local_state = 'READY', received_at = COALESCE(received_at, ?), updated_at = ?, "
            "thumbnail_state = ?, remote_state = CASE WHEN ? THEN 'PENDING' ELSE remote_state END "
            "WHERE asset_id = ?",
            (now, now, thumb_state, 1 if settings.drive_enabled else 0, asset["asset_id"]),
        )
        conn.execute(
            "INSERT INTO asset_locations (asset_id, provider, locator, state, size_bytes, sha256, verified_at, "
            "last_checked_at, created_at, updated_at) VALUES (?, 'local', ?, 'READY', ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(asset_id, provider) DO UPDATE SET locator = excluded.locator, state = 'READY', "
            "size_bytes = excluded.size_bytes, sha256 = excluded.sha256, verified_at = excluded.verified_at, "
            "last_checked_at = excluded.last_checked_at, updated_at = excluded.updated_at",
            (asset["asset_id"], sha256, size, sha256, now, now, now, now),
        )
        if thumb_state == "PENDING":
            jobs.enqueue(conn, "thumbnail", asset["asset_id"], priority=60, max_attempts=3, now=now)
        if settings.drive_enabled:
            jobs.enqueue(
                conn,
                "drive_upload",
                asset["asset_id"],
                priority=80,
                max_attempts=settings.job_max_attempts,
                now=now,
            )
        audit.record(
            conn,
            "ingestion.recovered" if recovered else "ingestion.finalized",
            actor_type=actor_type,
            actor_id=actor_id,
            asset_id=asset["asset_id"],
            source_app_id=upload["source_app_id"],
            ip=ip,
            details={
                "upload_id": upload_id,
                "size_bytes": size,
                "sha256": sha256,
                "deduplicated": deduplicated,
                "thumbnail_state": thumb_state,
            },
        )
        upload, asset = _get_upload_with_asset(conn, upload_id)
        assert upload is not None and asset is not None
        return build_ingestion_response(asset, upload, existing=False, source_slug=slug)


def complete_ingestion(
    conn: sqlite3.Connection,
    source_app: sqlite3.Row | dict[str, Any],
    upload_id: str,
) -> tuple[dict[str, Any], int]:
    source_app = dict(source_app)
    upload, asset = _get_upload_with_asset(conn, upload_id)
    if upload is None or asset is None or upload["source_app_id"] != source_app["id"]:
        raise LDHError(404, "upload_not_found", "Upload not found.", retryable=False)
    slug = _source_slug(conn, upload["source_app_id"])
    if upload["state"] == "FINALIZED" and asset["local_state"] == "READY":
        return build_ingestion_response(asset, upload, existing=True, source_slug=slug), 200
    retryable = upload["state"] in UPLOAD_ACTIVE_STATES
    raise LDHError(
        409,
        "upload_not_finalized",
        "The upload has not been finalized yet.",
        retryable=retryable,
        details={
            "upload_id": upload_id,
            "asset_id": asset["asset_id"],
            "state": upload["state"],
            "error_code": upload["error_code"],
        },
    )


# ---------------------------------------------------------------------------
# Recovery / housekeeping
# ---------------------------------------------------------------------------
def recover_stale_uploads(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    lease_seconds: int | None = None,
    now_dt: datetime | None = None,
    expire: bool = True,
) -> dict[str, int]:
    """Reconcile uploads interrupted by crashes and expire abandoned placeholders.

    - A stale UPLOADING upload whose verified object already exists in the object
      store is finalized (crash after atomic rename, before DB commit).
    - Any other stale UPLOADING upload is reset to RECEIVING with fresh staging.
    - Expired RECEIVING uploads are removed together with their placeholder asset,
      unless the verified object exists, in which case they are finalized.
    """
    store = ObjectStore(settings)
    now_dt = now_dt or utcnow()
    now = to_iso(now_dt)
    lease = settings.upload_lease_seconds if lease_seconds is None else lease_seconds
    cutoff = to_iso(now_dt - timedelta(seconds=lease))
    stats = {"finalized": 0, "reset": 0, "expired": 0}

    stale = conn.execute(
        "SELECT * FROM ingestion_uploads WHERE state = 'UPLOADING' AND updated_at <= ?", (cutoff,)
    ).fetchall()
    for upload in stale:
        check = store.verify_object(upload["expected_sha256"], int(upload["expected_size"]))
        if check.state == "READY":
            try:
                finalize_upload(
                    conn,
                    settings,
                    upload["upload_id"],
                    sha256=upload["expected_sha256"],
                    size=int(upload["expected_size"]),
                    deduplicated=False,
                    recovered=True,
                    actor_type="system",
                    actor_id="recovery",
                    source_app_id=upload["source_app_id"],
                    ip=None,
                )
                stats["finalized"] += 1
                continue
            except LDHError:  # pragma: no cover - asset vanished concurrently
                continue
        staging_to_remove: Path | None = None
        try:
            if upload["staging_name"]:
                staging_to_remove = store.staging_path(upload["staging_name"])
        except StorageError:
            staging_to_remove = None
        if staging_to_remove is not None:
            store.remove_file(staging_to_remove, allowed_root=settings.staging_dir)
        new_staging = f"{secrets.token_hex(16)}.part"
        with write_tx(conn):
            cursor = conn.execute(
                "UPDATE ingestion_uploads SET state = 'RECEIVING', staging_name = ?, bytes_received = 0, "
                "sha256_received = NULL, error_code = NULL, error_message = NULL, updated_at = ? "
                "WHERE upload_id = ? AND state = 'UPLOADING'",
                (new_staging, now, upload["upload_id"]),
            )
            if cursor.rowcount:
                stats["reset"] += 1

    if expire:
        expired = conn.execute(
            "SELECT u.*, a.source_asset_id AS source_asset_id, a.local_state AS asset_local_state "
            "FROM ingestion_uploads u JOIN assets a ON a.asset_id = u.asset_id "
            "WHERE u.state = 'RECEIVING' AND u.expires_at <= ?",
            (now,),
        ).fetchall()
        for upload in expired:
            check = store.verify_object(upload["expected_sha256"], int(upload["expected_size"]))
            if check.state == "READY":
                try:
                    finalize_upload(
                        conn,
                        settings,
                        upload["upload_id"],
                        sha256=upload["expected_sha256"],
                        size=int(upload["expected_size"]),
                        deduplicated=False,
                        recovered=True,
                        actor_type="system",
                        actor_id="recovery",
                        source_app_id=upload["source_app_id"],
                        ip=None,
                    )
                    stats["finalized"] += 1
                    continue
                except LDHError:  # pragma: no cover
                    continue
            staging_to_remove = None
            try:
                if upload["staging_name"]:
                    staging_to_remove = store.staging_path(upload["staging_name"])
            except StorageError:
                staging_to_remove = None
            removed = False
            with write_tx(conn):
                asset = conn.execute("SELECT * FROM assets WHERE asset_id = ?", (upload["asset_id"],)).fetchone()
                if asset is None or asset["local_state"] != "RECEIVING":
                    continue
                audit.record(
                    conn,
                    "ingestion.expired",
                    actor_type="system",
                    actor_id="maintenance",
                    asset_id=upload["asset_id"],
                    source_app_id=upload["source_app_id"],
                    details={
                        "upload_id": upload["upload_id"],
                        "source_asset_id": upload["source_asset_id"],
                        "expected_sha256": upload["expected_sha256"],
                    },
                )
                # Cascades to ingestion_uploads and asset_locations.
                conn.execute("DELETE FROM assets WHERE asset_id = ? AND local_state = 'RECEIVING'", (upload["asset_id"],))
                removed = True
            if removed:
                if staging_to_remove is not None:
                    store.remove_file(staging_to_remove, allowed_root=settings.staging_dir)
                stats["expired"] += 1

    return stats
