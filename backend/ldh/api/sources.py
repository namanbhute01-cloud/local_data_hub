from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Request

from ..db.connection import write_tx
from ..models.ingestion import CredentialCreateRequest, SourceCreateRequest
from ..services import audit
from ..services import sources as sources_service
from ..services.errors import LDHError
from ..util import CREDENTIAL_ID_RE, SOURCE_ID_RE
from .deps import OwnerContext, get_client_ip, get_db, require_csrf, require_owner

router = APIRouter(prefix="/v1/sources", tags=["sources"])


def _check_source_id(source_id: str) -> str:
    if not SOURCE_ID_RE.match(source_id):
        raise LDHError(404, "source_not_found", "Source application not found.", retryable=False)
    return source_id


def _check_credential_id(credential_id: str) -> str:
    if not CREDENTIAL_ID_RE.match(credential_id):
        raise LDHError(404, "credential_not_found", "API credential not found.", retryable=False)
    return credential_id


@router.get("")
def list_sources(
    conn: sqlite3.Connection = Depends(get_db),
    _owner: OwnerContext = Depends(require_owner),
) -> dict:
    return {"items": sources_service.list_sources(conn)}


@router.post("", status_code=201)
def create_source(
    body: SourceCreateRequest,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    owner: OwnerContext = Depends(require_csrf),
) -> dict:
    return sources_service.create_source(
        conn,
        body.slug,
        body.display_name,
        body.description,
        actor_type="owner",
        actor_id=owner.user["username"],
    )


@router.post("/{source_id}/credentials", status_code=201)
def create_credential(
    source_id: str,
    body: CredentialCreateRequest,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    owner: OwnerContext = Depends(require_csrf),
) -> dict:
    _check_source_id(source_id)
    credential, raw_key = sources_service.create_credential(
        conn, source_id, label=body.label, actor_type="owner", actor_id=owner.user["username"]
    )
    return {
        "credential": credential,
        "api_key": raw_key,
        "warning": "Store this key now. It is shown once and only a hash is retained by the hub.",
    }


@router.post("/{source_id}/credentials/{credential_id}/revoke")
def revoke_credential(
    source_id: str,
    credential_id: str,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    owner: OwnerContext = Depends(require_csrf),
) -> dict:
    _check_source_id(source_id)
    _check_credential_id(credential_id)
    credential = sources_service.revoke_credential(
        conn, source_id, credential_id, actor_type="owner", actor_id=owner.user["username"]
    )
    return {"credential": credential}


def _set_enabled(conn: sqlite3.Connection, source_id: str, enabled: bool, request: Request, owner: OwnerContext) -> dict:
    _check_source_id(source_id)
    source = sources_service.set_source_enabled(
        conn, source_id, enabled, actor_type="owner", actor_id=owner.user["username"]
    )
    return {"source": source}


@router.post("/{source_id}/enable")
def enable_source(
    source_id: str,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    owner: OwnerContext = Depends(require_csrf),
) -> dict:
    return _set_enabled(conn, source_id, True, request, owner)


@router.post("/{source_id}/disable")
def disable_source(
    source_id: str,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    owner: OwnerContext = Depends(require_csrf),
) -> dict:
    return _set_enabled(conn, source_id, False, request, owner)
