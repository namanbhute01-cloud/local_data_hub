from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..util import iso_now


def record(
    conn: sqlite3.Connection,
    event_type: str,
    *,
    actor_type: str,
    actor_id: str | None = None,
    asset_id: str | None = None,
    source_app_id: str | None = None,
    ip: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Append an audit event. Never pass secrets (passwords, raw keys, tokens) here."""
    conn.execute(
        "INSERT INTO audit_events (occurred_at, event_type, actor_type, actor_id, asset_id, source_app_id, ip, details_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            iso_now(),
            event_type,
            actor_type,
            actor_id,
            asset_id,
            source_app_id,
            ip,
            json.dumps(details or {}, ensure_ascii=False, separators=(",", ":")),
        ),
    )


def list_events(
    conn: sqlite3.Connection,
    *,
    limit: int = 50,
    before_id: int | None = None,
    event_type: str | None = None,
    asset_id: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if before_id is not None:
        clauses.append("id < ?")
        params.append(before_id)
    if event_type:
        clauses.append("event_type = ?")
        params.append(event_type)
    if asset_id:
        clauses.append("asset_id = ?")
        params.append(asset_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)
    rows = conn.execute(
        f"SELECT id, occurred_at, event_type, actor_type, actor_id, asset_id, source_app_id, ip, details_json "
        f"FROM audit_events {where} ORDER BY id DESC LIMIT ?",
        params,
    ).fetchall()
    events = []
    for row in rows:
        item = dict(row)
        try:
            item["details"] = json.loads(item.pop("details_json"))
        except (ValueError, TypeError):
            item["details"] = {}
        events.append(item)
    return events
