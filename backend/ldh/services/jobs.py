from __future__ import annotations

import json
import logging
import random
import sqlite3
from datetime import timedelta
from typing import Any, Iterable

from ..config import Settings
from ..db.connection import write_tx
from ..util import iso_in, iso_now, new_id, to_iso, utcnow

logger = logging.getLogger(__name__)

JOB_DONE = "DONE"
JOB_FAILED = "FAILED"
JOB_CANCELLED = "CANCELLED"
JOB_PENDING = "PENDING"
JOB_LEASED = "LEASED"


def retry_delay(attempts: int, base_seconds: int, max_seconds: int, rng: random.Random | None = None) -> float:
    """Exponential backoff with 50–100% jitter. ``attempts`` is at least 1."""
    delay = min(max_seconds, base_seconds * (2 ** max(0, attempts - 1)))
    jitter_source = rng or random
    return max(0.0, delay * jitter_source.uniform(0.5, 1.0))


def enqueue(
    conn: sqlite3.Connection,
    job_type: str,
    asset_id: str | None,
    *,
    payload: dict[str, Any] | None = None,
    priority: int = 100,
    max_attempts: int = 8,
    replace: bool = False,
    now: str | None = None,
) -> str:
    """Create a durable job, or reuse the existing (job_type, asset_id) row.

    Safe to call inside an open write transaction. With ``replace=True`` an existing
    job (in any state) is reset to PENDING for a fresh set of attempts.
    """
    now = now or iso_now()
    existing = conn.execute(
        "SELECT job_id, state FROM jobs WHERE job_type = ? AND asset_id IS ?", (job_type, asset_id)
    ).fetchone()
    payload_json = json.dumps(payload or {}, ensure_ascii=False, separators=(",", ":"))
    if existing is None:
        job_id = new_id("job")
        conn.execute(
            "INSERT INTO jobs (job_id, job_type, asset_id, payload_json, state, attempts, max_attempts, priority, "
            "available_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)",
            (job_id, job_type, asset_id, payload_json, JOB_PENDING, max_attempts, priority, now, now, now),
        )
        return job_id
    job_id = existing["job_id"]
    if replace:
        conn.execute(
            "UPDATE jobs SET payload_json = ?, state = ?, attempts = 0, max_attempts = ?, priority = ?, "
            "available_at = ?, lease_owner = NULL, lease_expires_at = NULL, last_error = NULL, result_json = NULL, "
            "updated_at = ?, finished_at = NULL WHERE job_id = ?",
            (payload_json, JOB_PENDING, max_attempts, priority, now, now, job_id),
        )
    return job_id


def claim_next(
    conn: sqlite3.Connection,
    worker_id: str,
    job_types: Iterable[str],
    lease_seconds: int,
    *,
    now_dt=None,
) -> dict[str, Any] | None:
    """Atomically lease the next runnable job (or an expired lease)."""
    types = list(job_types)
    if not types:
        return None
    now_dt = now_dt or utcnow()
    now = to_iso(now_dt)
    lease_until = to_iso(now_dt + timedelta(seconds=lease_seconds))
    placeholders = ",".join("?" for _ in types)
    with write_tx(conn):
        row = conn.execute(
            f"SELECT * FROM jobs WHERE job_type IN ({placeholders}) AND ("
            "  (state = ? AND available_at <= ?) OR "
            "  (state = ? AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?)"
            ") ORDER BY priority ASC, available_at ASC, created_at ASC LIMIT 1",
            (*types, JOB_PENDING, now, JOB_LEASED, now),
        ).fetchone()
        if row is None:
            return None
        new_attempts = int(row["attempts"]) + 1
        conn.execute(
            "UPDATE jobs SET state = ?, lease_owner = ?, lease_expires_at = ?, attempts = ?, updated_at = ? "
            "WHERE job_id = ?",
            (JOB_LEASED, worker_id, lease_until, new_attempts, now, row["job_id"]),
        )
        claimed = dict(row)
        claimed.update(
            {
                "state": JOB_LEASED,
                "lease_owner": worker_id,
                "lease_expires_at": lease_until,
                "attempts": new_attempts,
                "updated_at": now,
            }
        )
        return claimed


def complete_job(
    conn: sqlite3.Connection,
    job_id: str,
    worker_id: str,
    result: dict[str, Any] | None = None,
    *,
    now: str | None = None,
) -> bool:
    now = now or iso_now()
    cursor = conn.execute(
        "UPDATE jobs SET state = ?, result_json = ?, last_error = NULL, lease_owner = NULL, lease_expires_at = NULL, "
        "updated_at = ?, finished_at = ? WHERE job_id = ? AND lease_owner = ? AND state = ?",
        (JOB_DONE, json.dumps(result or {}, ensure_ascii=False), now, now, job_id, worker_id, JOB_LEASED),
    )
    return cursor.rowcount == 1


def fail_job(
    conn: sqlite3.Connection,
    job_id: str,
    worker_id: str,
    error: str,
    *,
    retryable: bool,
    base_seconds: int,
    max_seconds: int,
    now_dt=None,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """Release a leased job: schedule a jittered retry or mark it FAILED."""
    now_dt = now_dt or utcnow()
    now = to_iso(now_dt)
    error_text = (error or "unknown error")[:2000]
    with write_tx(conn):
        row = conn.execute(
            "SELECT * FROM jobs WHERE job_id = ? AND lease_owner = ? AND state = ?", (job_id, worker_id, JOB_LEASED)
        ).fetchone()
        if row is None:
            return {"state": "NOT_LEASED", "available_at": None, "attempts": None}
        attempts = int(row["attempts"])
        if retryable and attempts < int(row["max_attempts"]):
            delay = retry_delay(attempts, base_seconds, max_seconds, rng)
            available_at = to_iso(now_dt + timedelta(seconds=delay))
            conn.execute(
                "UPDATE jobs SET state = ?, available_at = ?, lease_owner = NULL, lease_expires_at = NULL, "
                "last_error = ?, updated_at = ? WHERE job_id = ?",
                (JOB_PENDING, available_at, error_text, now, job_id),
            )
            return {"state": JOB_PENDING, "available_at": available_at, "attempts": attempts, "delay_seconds": delay}
        conn.execute(
            "UPDATE jobs SET state = ?, lease_owner = NULL, lease_expires_at = NULL, last_error = ?, "
            "updated_at = ?, finished_at = ? WHERE job_id = ?",
            (JOB_FAILED, error_text, now, now, job_id),
        )
        return {"state": JOB_FAILED, "available_at": None, "attempts": attempts, "delay_seconds": None}


def recover_expired_leases(conn: sqlite3.Connection, job_types: Iterable[str] | None = None, *, now: str | None = None) -> int:
    """Reset leased jobs whose lease expired (startup recovery / periodic sweep)."""
    now = now or iso_now()
    types = list(job_types) if job_types is not None else None
    with write_tx(conn):
        clauses = ["state = ?", "lease_expires_at IS NOT NULL", "lease_expires_at <= ?"]
        params: list[Any] = [JOB_LEASED, now]
        if types:
            clauses.append(f"job_type IN ({','.join('?' for _ in types)})")
            params.extend(types)
        rows = conn.execute(f"SELECT job_id, attempts, max_attempts FROM jobs WHERE {' AND '.join(clauses)}", params).fetchall()
        recovered = 0
        for row in rows:
            if int(row["attempts"]) >= int(row["max_attempts"]):
                conn.execute(
                    "UPDATE jobs SET state = ?, lease_owner = NULL, lease_expires_at = NULL, "
                    "last_error = COALESCE(last_error, 'lease expired after maximum attempts'), updated_at = ?, "
                    "finished_at = ? WHERE job_id = ?",
                    (JOB_FAILED, now, now, row["job_id"]),
                )
            else:
                conn.execute(
                    "UPDATE jobs SET state = ?, lease_owner = NULL, lease_expires_at = NULL, available_at = ?, "
                    "updated_at = ? WHERE job_id = ?",
                    (JOB_PENDING, now, now, row["job_id"]),
                )
            recovered += 1
        return recovered


def reset_failed_job(conn: sqlite3.Connection, job_id: str, *, now: str | None = None) -> bool:
    """Requeue a FAILED job with a fresh attempt budget. Returns True if reset."""
    now = now or iso_now()
    cursor = conn.execute(
        "UPDATE jobs SET state = ?, attempts = 0, available_at = ?, lease_owner = NULL, lease_expires_at = NULL, "
        "last_error = NULL, result_json = NULL, updated_at = ?, finished_at = NULL WHERE job_id = ? AND state = ?",
        (JOB_PENDING, now, now, job_id, JOB_FAILED),
    )
    return cursor.rowcount == 1


def get_job(conn: sqlite3.Connection, job_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    return dict(row) if row else None


def serialize_job(row: dict[str, Any] | sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    for key, target in (("payload_json", "payload"), ("result_json", "result")):
        raw = item.pop(key, None)
        try:
            item[target] = json.loads(raw) if raw else ({} if target == "payload" else None)
        except (ValueError, TypeError):
            item[target] = {} if target == "payload" else None
    return item


def retry_available_at(settings: Settings, attempts: int) -> str:
    return iso_in(retry_delay(attempts, settings.job_retry_base_seconds, settings.job_retry_max_seconds))
