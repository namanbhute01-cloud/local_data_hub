from __future__ import annotations

import logging
import re
import sqlite3
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any

from ..config import Settings
from ..db.connection import write_tx
from ..util import iso_now, new_id, parse_iso, to_iso, utcnow
from . import audit
from .errors import LDHError
from .security import (
    generate_csrf_token,
    generate_session_token,
    hash_password,
    hash_session_token,
    verify_password,
)

logger = logging.getLogger(__name__)

USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{1,63}$")
MIN_PASSWORD_LENGTH = 8


@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    # Used to equalize timing when the username does not exist.
    return hash_password("ldh-timing-equalization-dummy-password")


def validate_username(username: str) -> str:
    username = username.strip()
    if not USERNAME_RE.match(username):
        raise LDHError(
            422,
            "invalid_username",
            "Username must be 2..64 characters: letters, digits, dot, underscore, @ or dash.",
        )
    return username


def validate_password(password: str) -> str:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        raise LDHError(422, "weak_password", f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")
    if len(password) > 256:
        raise LDHError(422, "invalid_password", "Password is too long.")
    return password


def count_users(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"])


def bootstrap_required(conn: sqlite3.Connection) -> bool:
    return count_users(conn) == 0


def create_owner(conn: sqlite3.Connection, username: str, password: str) -> dict[str, Any]:
    username = validate_username(username)
    validate_password(password)
    now = iso_now()
    user_id = new_id("usr", 8)
    password_hash = hash_password(password)
    with write_tx(conn):
        existing = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
        if existing is not None:
            raise LDHError(409, "user_exists", "A user with this username already exists.")
        conn.execute(
            "INSERT INTO users (id, username, password_hash, created_at) VALUES (?, ?, ?, ?)",
            (user_id, username, password_hash, now),
        )
        audit.record(conn, "owner.created", actor_type="system", actor_id="cli", details={"username": username})
    return {"id": user_id, "username": username, "created_at": now}


def set_password(conn: sqlite3.Connection, username: str, password: str) -> None:
    validate_password(password)
    password_hash = hash_password(password)
    with write_tx(conn):
        user = conn.execute("SELECT id FROM users WHERE username = ?", (username.strip(),)).fetchone()
        if user is None:
            raise LDHError(404, "user_not_found", "User not found.")
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, user["id"]))
        # Revoke all existing sessions for that user on password change.
        conn.execute(
            "UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
            (iso_now(), user["id"]),
        )
        audit.record(conn, "owner.password_changed", actor_type="system", actor_id="cli", details={"username": username})


# --- Login throttling -------------------------------------------------------
def _throttle_keys(ip: str | None, username: str) -> list[str]:
    keys = [f"user:{username.strip().lower()}"]
    if ip:
        keys.append(f"ip:{ip}")
    return keys


def check_throttle(conn: sqlite3.Connection, keys: list[str], now_dt: datetime) -> None:
    now = to_iso(now_dt)
    for key in keys:
        row = conn.execute("SELECT locked_until FROM auth_throttle WHERE key = ?", (key,)).fetchone()
        if row is not None and row["locked_until"] and row["locked_until"] > now:
            retry_after = max(1, int((parse_iso(row["locked_until"]) - now_dt).total_seconds()) + 1)
            raise LDHError(
                429,
                "rate_limited",
                "Too many failed login attempts. Try again later.",
                retryable=True,
                headers={"Retry-After": str(retry_after)},
                details={"retry_after_seconds": retry_after},
            )


def register_failure(conn: sqlite3.Connection, keys: list[str], settings: Settings, now_dt: datetime) -> None:
    now = to_iso(now_dt)
    window_cutoff = now_dt - timedelta(seconds=settings.login_window_seconds)
    with write_tx(conn):
        for key in keys:
            row = conn.execute("SELECT * FROM auth_throttle WHERE key = ?", (key,)).fetchone()
            if row is None or parse_iso(row["window_started_at"]) < window_cutoff:
                conn.execute(
                    "INSERT INTO auth_throttle (key, failures, window_started_at, locked_until, updated_at) "
                    "VALUES (?, 1, ?, NULL, ?) ON CONFLICT(key) DO UPDATE SET failures = 1, "
                    "window_started_at = excluded.window_started_at, locked_until = NULL, updated_at = excluded.updated_at",
                    (key, now, now),
                )
            else:
                failures = int(row["failures"]) + 1
                locked_until = None
                if failures >= settings.login_max_failures:
                    lock_seconds = min(
                        settings.login_lockout_max_seconds,
                        settings.login_lockout_base_seconds * (2 ** (failures - settings.login_max_failures)),
                    )
                    locked_until = to_iso(now_dt + timedelta(seconds=lock_seconds))
                conn.execute(
                    "UPDATE auth_throttle SET failures = ?, locked_until = ?, updated_at = ? WHERE key = ?",
                    (failures, locked_until, now, key),
                )


def clear_throttle(conn: sqlite3.Connection, keys: list[str]) -> None:
    with write_tx(conn):
        for key in keys:
            conn.execute("DELETE FROM auth_throttle WHERE key = ?", (key,))


# --- Login / sessions -------------------------------------------------------
def login(
    conn: sqlite3.Connection,
    settings: Settings,
    username: str,
    password: str,
    *,
    ip: str | None,
    user_agent: str | None = None,
    now_dt: datetime | None = None,
) -> tuple[dict[str, Any], str]:
    now_dt = now_dt or utcnow()
    username = username.strip()
    keys = _throttle_keys(ip, username)
    check_throttle(conn, keys, now_dt)

    user = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    authenticated = False
    if user is not None and user["disabled_at"] is None:
        authenticated = verify_password(password, user["password_hash"])
    else:
        verify_password(password, _dummy_hash())

    if not authenticated:
        register_failure(conn, keys, settings, now_dt)
        audit.record(
            conn,
            "auth.login_failed",
            actor_type="anonymous",
            actor_id=username[:64] or None,
            ip=ip,
            details={"reason": "invalid_credentials"},
        )
        raise LDHError(401, "invalid_credentials", "Invalid username or password.", retryable=False)

    clear_throttle(conn, keys)
    now = to_iso(now_dt)
    expires_at = to_iso(now_dt + timedelta(hours=settings.session_ttl_hours))
    token = generate_session_token()
    csrf_token = generate_csrf_token()
    session_id = new_id("ses", 8)
    with write_tx(conn):
        conn.execute(
            "INSERT INTO sessions (id, user_id, token_hash, csrf_token, created_at, expires_at, last_seen_at, ip, user_agent) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                user["id"],
                hash_session_token(token),
                csrf_token,
                now,
                expires_at,
                now,
                ip,
                (user_agent or "")[:300],
            ),
        )
        audit.record(
            conn,
            "auth.login_success",
            actor_type="owner",
            actor_id=user["username"],
            ip=ip,
            details={"session_id": session_id},
        )
    return (
        {
            "user": {"id": user["id"], "username": user["username"]},
            "csrf_token": csrf_token,
            "expires_at": expires_at,
            "session_id": session_id,
        },
        token,
    )


def resolve_session(conn: sqlite3.Connection, token: str, *, now_dt: datetime | None = None) -> dict[str, Any] | None:
    if not token or len(token) > 256:
        return None
    now_dt = now_dt or utcnow()
    now = to_iso(now_dt)
    row = conn.execute(
        "SELECT s.id AS session_id, s.user_id, s.csrf_token, s.expires_at, s.created_at, s.last_seen_at, "
        "u.username, u.disabled_at FROM sessions s JOIN users u ON u.id = s.user_id "
        "WHERE s.token_hash = ? AND s.revoked_at IS NULL AND s.expires_at > ?",
        (hash_session_token(token), now),
    ).fetchone()
    if row is None or row["disabled_at"] is not None:
        return None
    session = dict(row)
    # Throttle last_seen writes to at most once per minute.
    try:
        last_seen = parse_iso(session["last_seen_at"]) if session["last_seen_at"] else None
        if last_seen is None or (now_dt - last_seen).total_seconds() > 60:
            conn.execute("UPDATE sessions SET last_seen_at = ? WHERE id = ?", (now, session["session_id"]))
            session["last_seen_at"] = now
    except Exception:  # pragma: no cover - never fail auth on bookkeeping
        pass
    return session


def logout(conn: sqlite3.Connection, session: dict[str, Any], *, ip: str | None = None) -> None:
    with write_tx(conn):
        conn.execute("UPDATE sessions SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (iso_now(), session["session_id"]))
        audit.record(
            conn,
            "auth.logout",
            actor_type="owner",
            actor_id=session.get("username"),
            ip=ip,
            details={"session_id": session["session_id"]},
        )
