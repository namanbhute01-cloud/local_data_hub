from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Iterator
from urllib.parse import urlsplit

from fastapi import Depends, Request

from ..config import Settings
from ..db.connection import connect
from ..services import auth_service
from ..services import sources as sources_service
from ..services.errors import LDHError
from ..services.security import constant_time_equals


def get_settings_dep(request: Request) -> Settings:
    return request.app.state.settings


def get_db(request: Request) -> Iterator[sqlite3.Connection]:
    settings: Settings = request.app.state.settings
    conn = connect(settings)
    try:
        yield conn
    finally:
        conn.close()


def get_client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


@dataclass
class OwnerContext:
    session: dict[str, Any]
    user: dict[str, Any]


def require_owner(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings_dep),
) -> OwnerContext:
    token = request.cookies.get(settings.session_cookie_name)
    session = auth_service.resolve_session(conn, token) if token else None
    if session is None:
        raise LDHError(401, "unauthenticated", "Authentication required.", retryable=False)
    return OwnerContext(session=session, user={"id": session["user_id"], "username": session["username"]})


def require_csrf(request: Request, owner: OwnerContext = Depends(require_owner)) -> OwnerContext:
    header = request.headers.get("x-csrf-token") or ""
    if not header or not constant_time_equals(header, owner.session["csrf_token"]):
        raise LDHError(403, "csrf_failed", "Missing or invalid CSRF token.", retryable=False)
    origin = request.headers.get("origin")
    if origin:
        host = request.headers.get("host", "")
        if urlsplit(origin).netloc != host:
            raise LDHError(403, "csrf_failed", "Cross-origin request rejected.", retryable=False)
    return owner


@dataclass
class SourceContext:
    source: dict[str, Any]
    credential: dict[str, Any]


def _extract_api_key(request: Request) -> str | None:
    authorization = request.headers.get("authorization")
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
        if token:
            return token
    key = request.headers.get("x-api-key")
    if key and key.strip():
        return key.strip()
    return None


def require_source(request: Request, conn: sqlite3.Connection = Depends(get_db)) -> SourceContext:
    raw_key = _extract_api_key(request)
    if not raw_key:
        raise LDHError(
            401,
            "missing_api_key",
            "Provide a source API key via 'Authorization: Bearer <key>' or 'X-API-Key'.",
            retryable=False,
            headers={"WWW-Authenticate": "Bearer"},
        )
    result = sources_service.authenticate_api_key(conn, raw_key)
    return SourceContext(source=result["source"], credential=result["credential"])
