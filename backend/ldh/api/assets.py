from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse

from ..config import Settings
from ..db.connection import write_tx
from ..services import asset_catalogue, audit, jobs, media, thumbnails
from ..services.errors import LDHError
from ..services.object_store import ObjectStore
from ..services.security import can_render_inline, content_disposition, serve_mime_for
from ..util import iso_now, normalize_timestamp, to_iso
from .deps import (
    OwnerContext,
    get_client_ip,
    get_db,
    get_settings_dep,
    require_csrf,
    require_owner,
)

router = APIRouter(prefix="/v1/assets", tags=["assets"])

DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _date_bound(value: str | None, *, end: bool) -> str | None:
    if not value:
        return None
    try:
        if DATE_ONLY_RE.match(value):
            dt = datetime.fromisoformat(value + "T00:00:00+00:00")
            if end:
                dt = dt + timedelta(days=1) - timedelta(milliseconds=1)
            return to_iso(dt)
        return normalize_timestamp(value)
    except ValueError as exc:
        raise LDHError(422, "invalid_filter", "Date filters must be ISO-8601 dates or timestamps.") from exc


@router.get("")
def list_assets(
    page: int = Query(1, ge=1),
    limit: int = Query(24, ge=1, le=asset_catalogue.MAX_PAGE_SIZE),
    source_app: str | None = Query(None, max_length=63),
    asset_type: str | None = Query(None, max_length=64),
    tag: str | None = Query(None, max_length=64),
    q: str | None = Query(None, max_length=200),
    mime_type: str | None = Query(None, max_length=128),
    mime_family: str | None = Query(None, max_length=24),
    local_state: str | None = Query(None, max_length=16),
    remote_state: str | None = Query(None, max_length=24),
    summary: str | None = Query(None, max_length=24),
    created_from: str | None = Query(None, max_length=40),
    created_to: str | None = Query(None, max_length=40),
    sort: str = Query("newest", pattern="^(newest|oldest)$"),
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings_dep),
    _owner: OwnerContext = Depends(require_owner),
) -> dict:
    store = ObjectStore(settings)
    return asset_catalogue.list_assets(
        conn,
        store,
        page=page,
        limit=limit,
        source_app=source_app,
        asset_type=asset_type,
        tag=tag,
        q=q,
        mime_type=mime_type,
        mime_family=mime_family,
        local_state=local_state,
        remote_state=remote_state,
        summary=summary,
        created_from=_date_bound(created_from, end=False),
        created_to=_date_bound(created_to, end=True),
        sort=sort,
    )


@router.get("/{asset_id}")
def get_asset(
    asset_id: str,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings_dep),
    _owner: OwnerContext = Depends(require_owner),
) -> dict:
    store = ObjectStore(settings)
    detail = asset_catalogue.get_asset_detail(conn, store, asset_id)
    if detail is None:
        raise LDHError(404, "asset_not_found", "Asset not found.", retryable=False)
    return detail


@router.get("/{asset_id}/content")
def get_asset_content(
    asset_id: str,
    request: Request,
    download: bool = Query(False),
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings_dep),
    owner: OwnerContext = Depends(require_owner),
) -> FileResponse:
    row = asset_catalogue.get_asset_row(conn, asset_id)
    if row is None:
        raise LDHError(404, "asset_not_found", "Asset not found.", retryable=False)
    store = ObjectStore(settings)
    provider = getattr(request.app.state, "provider", None)
    path, origin = media.resolve_content_path(conn, settings, store, provider, row)
    inline = (not download) and can_render_inline(row["mime_type"])
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Cache-Control": "private, no-store" if (download or not inline) else "private, max-age=0, must-revalidate",
        "Content-Disposition": content_disposition(row["filename"], inline=inline),
        "ETag": f'"{row["sha256"]}"',
    }
    audit.record(
        conn,
        "asset.downloaded" if download else "asset.content_accessed",
        actor_type="owner",
        actor_id=owner.user["username"],
        asset_id=asset_id,
        ip=get_client_ip(request),
        details={"download": bool(download), "origin": origin, "mime_type": row["mime_type"]},
    )
    return FileResponse(path, media_type=serve_mime_for(row["mime_type"]), headers=headers)


@router.get("/{asset_id}/thumbnail")
def get_asset_thumbnail(
    asset_id: str,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings_dep),
    _owner: OwnerContext = Depends(require_owner),
) -> FileResponse:
    row = asset_catalogue.get_asset_row(conn, asset_id)
    if row is None:
        raise LDHError(404, "asset_not_found", "Asset not found.", retryable=False)
    store = ObjectStore(settings)
    path = thumbnails.ensure_thumbnail_file(conn, settings, store, row)
    if path is None:
        raise LDHError(
            404,
            "thumbnail_not_available",
            "No thumbnail is available for this asset.",
            retryable=False,
            details={"mime_type": row["mime_type"], "thumbnail_state": row["thumbnail_state"]},
        )
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Cache-Control": "private, max-age=300",
    }
    return FileResponse(path, media_type="image/jpeg", headers=headers)


@router.post("/{asset_id}/verify")
def verify_asset(
    asset_id: str,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings_dep),
    owner: OwnerContext = Depends(require_csrf),
) -> dict:
    store = ObjectStore(settings)
    return asset_catalogue.verify_asset_local(
        conn,
        settings,
        store,
        asset_id,
        actor_type="owner",
        actor_id=owner.user["username"],
        ip=get_client_ip(request),
    )


@router.post("/{asset_id}/replicate", status_code=202)
def replicate_asset(
    asset_id: str,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings_dep),
    owner: OwnerContext = Depends(require_csrf),
) -> dict:
    from fastapi.responses import JSONResponse

    row = asset_catalogue.get_asset_row(conn, asset_id)
    if row is None:
        raise LDHError(404, "asset_not_found", "Asset not found.", retryable=False)
    if not settings.drive_enabled:
        raise LDHError(409, "drive_not_configured", "Google Drive replication is not enabled on this hub.", retryable=False)
    if row["local_state"] != "READY":
        raise LDHError(409, "local_object_not_ready", "The local object is not READY; cannot replicate it.", retryable=False)
    if row["remote_state"] == "VERIFIED":
        return {"queued": False, "remote_state": "VERIFIED", "asset_id": asset_id}
    if row["remote_state"] in ("PENDING", "UPLOADING", "RETRY_WAIT"):
        with write_tx(conn):
            job_id = jobs.enqueue(
                conn,
                "drive_upload",
                asset_id,
                priority=80,
                max_attempts=settings.job_max_attempts,
                replace=False,
            )
        return {"queued": True, "remote_state": row["remote_state"], "asset_id": asset_id, "job_id": job_id}
    now = iso_now()
    with write_tx(conn):
        conn.execute("UPDATE assets SET remote_state = 'PENDING', updated_at = ? WHERE asset_id = ?", (now, asset_id))
        job_id = jobs.enqueue(
            conn,
            "drive_upload",
            asset_id,
            priority=80,
            max_attempts=settings.job_max_attempts,
            replace=True,
            now=now,
        )
        audit.record(
            conn,
            "asset.replication_requested",
            actor_type="owner",
            actor_id=owner.user["username"],
            asset_id=asset_id,
            ip=get_client_ip(request),
            details={"job_id": job_id},
        )
    return {"queued": True, "remote_state": "PENDING", "asset_id": asset_id, "job_id": job_id}
