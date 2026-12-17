from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Query, Request

from ..config import Settings
from ..db.connection import write_tx
from ..services import audit, jobs as jobs_service
from ..services.errors import LDHError
from ..util import JOB_ID_RE, iso_now
from .deps import OwnerContext, get_client_ip, get_db, get_settings_dep, require_csrf, require_owner

router = APIRouter(prefix="/v1/jobs", tags=["jobs"])

JOB_STATES = ("PENDING", "LEASED", "DONE", "FAILED", "CANCELLED")


@router.get("")
def list_jobs(
    state: str | None = Query(None, max_length=16),
    job_type: str | None = Query(None, max_length=64),
    asset_id: str | None = Query(None, max_length=64),
    page: int = Query(1, ge=1),
    limit: int = Query(25, ge=1, le=100),
    conn: sqlite3.Connection = Depends(get_db),
    _owner: OwnerContext = Depends(require_owner),
) -> dict:
    if state and state not in JOB_STATES:
        raise LDHError(422, "invalid_filter", "Unsupported job state filter.", details={"allowed": list(JOB_STATES)})
    clauses: list[str] = []
    params: list = []
    if state:
        clauses.append("j.state = ?")
        params.append(state)
    if job_type:
        clauses.append("j.job_type = ?")
        params.append(job_type)
    if asset_id:
        clauses.append("j.asset_id = ?")
        params.append(asset_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    total = int(conn.execute(f"SELECT COUNT(*) AS c FROM jobs j {where}", params).fetchone()["c"])
    rows = conn.execute(
        "SELECT j.*, a.filename AS asset_filename, a.asset_type AS asset_type, s.slug AS source_app "
        "FROM jobs j LEFT JOIN assets a ON a.asset_id = j.asset_id "
        "LEFT JOIN source_apps s ON s.id = a.source_app_id "
        f"{where} ORDER BY j.created_at DESC, j.job_id DESC LIMIT ? OFFSET ?",
        (*params, limit, (page - 1) * limit),
    ).fetchall()
    items = []
    for row in rows:
        item = jobs_service.serialize_job(row)
        item["asset_filename"] = item.pop("asset_filename", None)
        item["asset_type"] = item.pop("asset_type", None)
        item["source_app"] = item.pop("source_app", None)
        items.append(item)
    pages = (total + limit - 1) // limit if total else 0
    return {"items": items, "page": page, "limit": limit, "total": total, "pages": pages, "has_next": page < pages}


@router.post("/{job_id}/retry")
def retry_job(
    job_id: str,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings_dep),
    owner: OwnerContext = Depends(require_csrf),
) -> dict:
    if not JOB_ID_RE.match(job_id):
        raise LDHError(404, "job_not_found", "Job not found.", retryable=False)
    job = jobs_service.get_job(conn, job_id)
    if job is None:
        raise LDHError(404, "job_not_found", "Job not found.", retryable=False)
    if job["state"] != jobs_service.JOB_FAILED:
        raise LDHError(
            409,
            "job_not_retryable",
            "Only FAILED jobs can be retried.",
            retryable=False,
            details={"job_id": job_id, "state": job["state"]},
        )
    if job["job_type"] in ("drive_upload", "drive_verify") and not settings.drive_enabled:
        raise LDHError(409, "drive_not_configured", "Google Drive replication is not enabled on this hub.", retryable=False)
    now = iso_now()
    with write_tx(conn):
        reset = jobs_service.reset_failed_job(conn, job_id, now=now)
        if not reset:  # pragma: no cover - concurrent state change
            raise LDHError(409, "job_not_retryable", "Job is no longer in a retryable state.", retryable=False)
        if job["asset_id"] and job["job_type"] in ("drive_upload", "drive_verify"):
            conn.execute(
                "UPDATE assets SET remote_state = 'PENDING', updated_at = ? WHERE asset_id = ? AND remote_state != 'VERIFIED'",
                (now, job["asset_id"]),
            )
        audit.record(
            conn,
            "job.retried",
            actor_type="owner",
            actor_id=owner.user["username"],
            asset_id=job["asset_id"],
            ip=get_client_ip(request),
            details={"job_id": job_id, "job_type": job["job_type"]},
        )
    updated = jobs_service.get_job(conn, job_id)
    return {"job": jobs_service.serialize_job(updated) if updated else None}
