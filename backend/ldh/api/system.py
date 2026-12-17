from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends

from ..config import Settings
from ..services import status as status_service
from ..services.object_store import ObjectStore
from .deps import OwnerContext, get_db, get_settings_dep, require_owner

router = APIRouter(prefix="/v1", tags=["system"])


@router.get("/overview")
def get_overview(
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings_dep),
    _owner: OwnerContext = Depends(require_owner),
) -> dict:
    return status_service.overview(conn, settings, ObjectStore(settings))


@router.get("/storage/status")
def get_storage_status(
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings_dep),
    _owner: OwnerContext = Depends(require_owner),
) -> dict:
    return status_service.storage_status(conn, settings, ObjectStore(settings))
