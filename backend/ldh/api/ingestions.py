from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from ..config import Settings
from ..models.ingestion import AssetManifest
from ..services import ingestion as ingestion_service
from ..services.errors import LDHError
from .deps import SourceContext, get_client_ip, get_db, get_settings_dep, require_source

router = APIRouter(prefix="/v1/ingestions", tags=["ingestions"])

_NO_STORE = {"Cache-Control": "no-store"}


def _validate_upload_id(upload_id: str) -> str:
    from ..util import UPLOAD_ID_RE

    if not UPLOAD_ID_RE.match(upload_id):
        raise LDHError(404, "upload_not_found", "Upload not found.", retryable=False)
    return upload_id


@router.post("", status_code=201)
def create_ingestion(
    manifest: AssetManifest,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings_dep),
    source: SourceContext = Depends(require_source),
) -> JSONResponse:
    payload, status_code = ingestion_service.create_ingestion(
        conn, settings, source.source, manifest, ip=get_client_ip(request)
    )
    return JSONResponse(content=payload, status_code=status_code, headers=_NO_STORE)


@router.put("/{upload_id}/content")
async def upload_content(
    upload_id: str,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings_dep),
    source: SourceContext = Depends(require_source),
) -> JSONResponse:
    _validate_upload_id(upload_id)
    payload, status_code = await ingestion_service.receive_upload_content(
        conn,
        settings,
        source.source,
        upload_id,
        request.stream(),
        ip=get_client_ip(request),
    )
    return JSONResponse(content=payload, status_code=status_code, headers=_NO_STORE)


@router.post("/{upload_id}/complete")
def complete_ingestion(
    upload_id: str,
    conn: sqlite3.Connection = Depends(get_db),
    source: SourceContext = Depends(require_source),
) -> JSONResponse:
    _validate_upload_id(upload_id)
    payload, status_code = ingestion_service.complete_ingestion(conn, source.source, upload_id)
    return JSONResponse(content=payload, status_code=status_code, headers=_NO_STORE)
