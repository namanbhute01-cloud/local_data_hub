from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from ..config import Settings
from ..services import status as status_service
from ..services.object_store import ObjectStore
from ..util import iso_now
from .deps import OwnerContext, get_db, get_settings_dep, require_owner

router = APIRouter(tags=["health"])


@router.get("/health/live")
def liveness() -> dict:
    return {"status": "ok", "service": "local-data-hub", "time": iso_now()}


@router.get("/health/ready")
def readiness(
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings_dep),
    _owner: OwnerContext = Depends(require_owner),
) -> JSONResponse:
    payload, http_status = status_service.readiness(conn, settings, ObjectStore(settings))
    return JSONResponse(content=payload, status_code=http_status)
