from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Query

from ..services import audit as audit_service
from .deps import OwnerContext, get_db, require_owner

router = APIRouter(prefix="/v1/audit", tags=["audit"])


@router.get("")
def list_audit_events(
    limit: int = Query(50, ge=1, le=200),
    before_id: int | None = Query(None, ge=1),
    event_type: str | None = Query(None, max_length=64),
    asset_id: str | None = Query(None, max_length=64),
    conn: sqlite3.Connection = Depends(get_db),
    _owner: OwnerContext = Depends(require_owner),
) -> dict:
    events = audit_service.list_events(conn, limit=limit, before_id=before_id, event_type=event_type, asset_id=asset_id)
    return {
        "items": events,
        "next_before_id": events[-1]["id"] if len(events) == limit and events else None,
    }
