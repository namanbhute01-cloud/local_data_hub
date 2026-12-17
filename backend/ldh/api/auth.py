from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Request, Response

from ..config import Settings
from ..models.ingestion import LoginRequest
from ..services import auth_service
from ..services.errors import LDHError
from .deps import OwnerContext, get_client_ip, get_db, get_settings_dep, require_csrf, require_owner

router = APIRouter(prefix="/v1/auth", tags=["auth"])


@router.get("/bootstrap-status")
def bootstrap_status(conn: sqlite3.Connection = Depends(get_db)) -> dict:
    return {"bootstrap_required": auth_service.bootstrap_required(conn)}


@router.post("/login")
def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings_dep),
) -> dict:
    payload, token = auth_service.login(
        conn,
        settings,
        body.username,
        body.password,
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    response.set_cookie(
        key=settings.session_cookie_name,
        value=token,
        max_age=settings.session_ttl_hours * 3600,
        httponly=True,
        samesite="lax",
        secure=settings.session_cookie_secure,
        path="/",
    )
    response.headers["Cache-Control"] = "no-store"
    payload.pop("session_id", None)
    return payload


@router.post("/logout")
def logout(
    request: Request,
    response: Response,
    conn: sqlite3.Connection = Depends(get_db),
    settings: Settings = Depends(get_settings_dep),
    owner: OwnerContext = Depends(require_csrf),
) -> dict:
    auth_service.logout(conn, owner.session, ip=get_client_ip(request))
    response.delete_cookie(key=settings.session_cookie_name, path="/")
    return {"status": "logged_out"}


@router.get("/me")
def me(owner: OwnerContext = Depends(require_owner)) -> dict:
    return {
        "user": owner.user,
        "csrf_token": owner.session["csrf_token"],
        "expires_at": owner.session["expires_at"],
        "session_id": owner.session["session_id"],
    }
