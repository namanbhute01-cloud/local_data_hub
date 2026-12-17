"""Generic durable SQLite outbox for Local Data Hub producers.

The helper is deliberately producer-agnostic and stdlib-only. A producer writes an
outbox row in the same local transaction as its own domain changes (or right after
its evidence file is durably written), then a background worker drains due rows by
calling :meth:`LDHClient.ingest`. When the hub is offline or slow, rows stay
``PENDING`` with exponential backoff; the producer's own workload is never blocked.

Schema (table name configurable, default ``ldh_outbox``)::

    id              INTEGER PRIMARY KEY AUTOINCREMENT
    dedupe_key      TEXT NOT NULL UNIQUE      -- stable producer asset id
    manifest_json   TEXT NOT NULL             -- v1.0 manifest document
    blob_path       TEXT NOT NULL             -- absolute path to the bytes to upload
    state           TEXT NOT NULL             -- PENDING | SENT | FAILED
    attempts        INTEGER NOT NULL
    next_attempt_at TEXT NOT NULL             -- ISO-8601 UTC, lexicographically sortable
    upload_id       TEXT
    last_error      TEXT
    created_at      TEXT NOT NULL
    updated_at      TEXT NOT NULL
    sent_at         TEXT
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

__all__ = ["Outbox", "OutboxRow", "OutboxError"]

_TABLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_STATES = ("PENDING", "SENT", "FAILED")


class OutboxError(Exception):
    """Raised for invalid outbox usage (bad table name, missing blob, ...)."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _to_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _parse_iso(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass
class OutboxRow:
    id: int
    dedupe_key: str
    manifest_json: str
    blob_path: str
    state: str
    attempts: int
    next_attempt_at: str
    upload_id: str | None
    last_error: str | None
    created_at: str
    updated_at: str
    sent_at: str | None

    def manifest(self) -> dict[str, Any]:
        value = json.loads(self.manifest_json)
        if not isinstance(value, dict):
            raise OutboxError(f"outbox row {self.id} has a non-object manifest")
        return value


def _row_from_sql(row: sqlite3.Row) -> OutboxRow:
    return OutboxRow(**{field: row[field] for field in OutboxRow.__dataclass_fields__})


class Outbox:
    """A small durable outbox backed by the producer's SQLite database.

    ``db_path`` may point at a dedicated outbox database or at the producer's own
    SQLite file (the table name is configurable to avoid collisions). The helper
    only reads/writes its own table and never touches producer tables.
    """

    def __init__(self, db_path: str | Path, *, table: str = "ldh_outbox", timeout: float = 30.0) -> None:
        if not _TABLE_RE.match(table):
            raise ValueError("table must be a valid SQL identifier")
        self.db_path = Path(db_path).expanduser()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.table = table
        self._timeout = timeout
        self.conn = sqlite3.connect(str(self.db_path), timeout=timeout, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {self.table} (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dedupe_key TEXT NOT NULL UNIQUE,
                manifest_json TEXT NOT NULL,
                blob_path TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'PENDING' CHECK (state IN ('PENDING', 'SENT', 'FAILED')),
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at TEXT NOT NULL,
                upload_id TEXT,
                last_error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                sent_at TEXT
            )
            """
        )
        self.conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{self.table}_due ON {self.table}(state, next_attempt_at)"
        )

    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:  # pragma: no cover
            pass

    def __enter__(self) -> "Outbox":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- Enqueue -------------------------------------------------------------
    def enqueue(
        self,
        dedupe_key: str,
        manifest: Mapping[str, Any],
        blob_path: str | Path,
        *,
        now: datetime | None = None,
        force: bool = False,
    ) -> int:
        """Add an item to the outbox, or update an unsent item with the same key.

        - ``SENT`` rows are immutable: re-enqueueing the same key returns the existing
          id and leaves it alone (the hub is already the source of truth).
        - ``PENDING`` / ``FAILED`` rows have their manifest/blob updated and are made
          due immediately. Use ``force=True`` to move a ``SENT`` row back to
          ``PENDING`` (e.g. after a known hub-side loss and an intentional re-upload).
        """
        key = str(dedupe_key).strip()
        if not key:
            raise ValueError("dedupe_key must be a non-empty string")
        blob = Path(blob_path).expanduser().resolve()
        manifest_json = json.dumps(dict(manifest), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        stamp = _to_iso(now or _utcnow())
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            existing = self.conn.execute(
                f"SELECT * FROM {self.table} WHERE dedupe_key = ?", (key,)
            ).fetchone()
            if existing is None:
                cursor = self.conn.execute(
                    f"INSERT INTO {self.table} (dedupe_key, manifest_json, blob_path, state, attempts, "
                    "next_attempt_at, created_at, updated_at) VALUES (?, ?, ?, 'PENDING', 0, ?, ?, ?)",
                    (key, manifest_json, str(blob), stamp, stamp, stamp),
                )
                row_id = int(cursor.lastrowid)
            elif existing["state"] == "SENT" and not force:
                row_id = int(existing["id"])
            else:
                self.conn.execute(
                    f"UPDATE {self.table} SET manifest_json = ?, blob_path = ?, state = 'PENDING', attempts = 0, "
                    "next_attempt_at = ?, upload_id = NULL, last_error = NULL, sent_at = NULL, updated_at = ? "
                    "WHERE id = ?",
                    (manifest_json, str(blob), stamp, stamp, existing["id"]),
                )
                row_id = int(existing["id"])
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return row_id

    # -- Queries -------------------------------------------------------------
    def get(self, row_id: int) -> OutboxRow | None:
        row = self.conn.execute(f"SELECT * FROM {self.table} WHERE id = ?", (row_id,)).fetchone()
        return _row_from_sql(row) if row is not None else None

    def get_by_key(self, dedupe_key: str) -> OutboxRow | None:
        row = self.conn.execute(
            f"SELECT * FROM {self.table} WHERE dedupe_key = ?", (dedupe_key,)
        ).fetchone()
        return _row_from_sql(row) if row is not None else None

    def due(self, *, now: datetime | None = None, limit: int = 50) -> list[OutboxRow]:
        stamp = _to_iso(now or _utcnow())
        rows = self.conn.execute(
            f"SELECT * FROM {self.table} WHERE state = 'PENDING' AND next_attempt_at <= ? "
            "ORDER BY next_attempt_at ASC, id ASC LIMIT ?",
            (stamp, max(1, int(limit))),
        ).fetchall()
        return [_row_from_sql(r) for r in rows]

    def stats(self) -> dict[str, int]:
        result = {state: 0 for state in _STATES}
        for row in self.conn.execute(f"SELECT state, COUNT(*) AS c FROM {self.table} GROUP BY state"):
            result[row["state"]] = int(row["c"])
        result["total"] = sum(result[state] for state in _STATES)
        return result

    def pending_count(self) -> int:
        row = self.conn.execute(
            f"SELECT COUNT(*) AS c FROM {self.table} WHERE state = 'PENDING'"
        ).fetchone()
        return int(row["c"])

    def rows(self, *, state: str | None = None) -> list[OutboxRow]:
        if state is not None:
            rows = self.conn.execute(
                f"SELECT * FROM {self.table} WHERE state = ? ORDER BY id ASC", (state,)
            ).fetchall()
        else:
            rows = self.conn.execute(f"SELECT * FROM {self.table} ORDER BY id ASC").fetchall()
        return [_row_from_sql(r) for r in rows]

    # -- State transitions ---------------------------------------------------
    def mark_sent(self, row_id: int, *, upload_id: str | None = None, now: datetime | None = None) -> None:
        stamp = _to_iso(now or _utcnow())
        self.conn.execute(
            f"UPDATE {self.table} SET state = 'SENT', upload_id = COALESCE(?, upload_id), last_error = NULL, "
            "sent_at = ?, updated_at = ? WHERE id = ?",
            (upload_id, stamp, stamp, row_id),
        )

    def mark_retry(
        self,
        row_id: int,
        *,
        error: str,
        delay_seconds: float,
        now: datetime | None = None,
        attempts: int | None = None,
    ) -> str:
        """Schedule another attempt. Returns the new ``next_attempt_at``."""
        base_dt = now or _utcnow()
        next_dt = base_dt + timedelta(seconds=max(0.0, delay_seconds))
        stamp = _to_iso(base_dt)
        next_stamp = _to_iso(next_dt)
        current = self.get(row_id)
        if current is None:
            raise OutboxError(f"outbox row {row_id} not found")
        new_attempts = (current.attempts + 1) if attempts is None else int(attempts)
        self.conn.execute(
            f"UPDATE {self.table} SET state = 'PENDING', attempts = ?, next_attempt_at = ?, last_error = ?, "
            "updated_at = ? WHERE id = ?",
            (new_attempts, next_stamp, error[:1000], stamp, row_id),
        )
        return next_stamp

    def mark_failed(self, row_id: int, *, error: str, now: datetime | None = None, attempts: int | None = None) -> None:
        stamp = _to_iso(now or _utcnow())
        current = self.get(row_id)
        if current is None:
            raise OutboxError(f"outbox row {row_id} not found")
        new_attempts = (current.attempts + 1) if attempts is None else int(attempts)
        self.conn.execute(
            f"UPDATE {self.table} SET state = 'FAILED', attempts = ?, last_error = ?, updated_at = ? WHERE id = ?",
            (new_attempts, error[:1000], stamp, row_id),
        )

    # -- Draining ------------------------------------------------------------
    def drain(
        self,
        client: Any,
        *,
        limit: int = 50,
        now: datetime | None = None,
        backoff_base: float = 2.0,
        backoff_max: float = 300.0,
        max_attempts: int = 8,
        stop_after_first_transport_error: bool = True,
    ) -> dict[str, int]:
        """Send due items through ``client.ingest``.

        Transport errors (hub offline/unreachable) stop the pass early unless
        ``stop_after_first_transport_error=False`` so a single drain call does not
        block on every backlog item while the hub is down. Permanent API errors
        (validation, checksum mismatch, idempotency conflict, disabled source) mark
        the row ``FAILED`` and require operator/producer attention.
        """
        from . import LDHAPIError, LDHConnectionError

        base = now or _utcnow()
        summary = {"processed": 0, "sent": 0, "retried": 0, "failed": 0}
        for row in self.due(now=base, limit=limit):
            summary["processed"] += 1
            blob = Path(row.blob_path)
            if not blob.is_file():
                self.mark_failed(
                    row.id,
                    error=f"blob_missing: {blob}",
                    now=base,
                    attempts=row.attempts,
                )
                summary["failed"] += 1
                continue
            try:
                manifest = row.manifest()
                result = client.ingest(manifest, file_path=blob)
            except LDHConnectionError as exc:
                message = f"{exc.__class__.__name__}: {exc}"
                delay = min(backoff_max, backoff_base * (2 ** row.attempts))
                if row.attempts + 1 >= max_attempts:
                    self.mark_failed(row.id, error=message, now=base)
                    summary["failed"] += 1
                else:
                    self.mark_retry(row.id, error=message, delay_seconds=delay, now=base)
                    summary["retried"] += 1
                if stop_after_first_transport_error:
                    break
            except LDHAPIError as exc:
                message = f"{exc.code}: {exc.message}"
                if exc.retryable and row.attempts + 1 < max_attempts:
                    delay = exc.retry_after if exc.retry_after is not None else min(
                        backoff_max, backoff_base * (2 ** row.attempts)
                    )
                    self.mark_retry(row.id, error=message, delay_seconds=delay, now=base)
                    summary["retried"] += 1
                else:
                    self.mark_failed(row.id, error=message, now=base)
                    summary["failed"] += 1
            else:
                self.mark_sent(row.id, upload_id=result.get("upload_id"), now=base)
                summary["sent"] += 1
        return summary

    # -- Maintenance ---------------------------------------------------------
    def retry_failed(self, row_ids: Iterable[int] | None = None, *, now: datetime | None = None) -> int:
        """Move FAILED rows back to PENDING (all, or the given ids) and reset attempts."""
        stamp = _to_iso(now or _utcnow())
        ids = list(row_ids) if row_ids is not None else None
        if ids:
            placeholders = ",".join("?" for _ in ids)
            cursor = self.conn.execute(
                f"UPDATE {self.table} SET state = 'PENDING', attempts = 0, next_attempt_at = ?, "
                f"last_error = NULL, updated_at = ? WHERE state = 'FAILED' AND id IN ({placeholders})",
                (stamp, stamp, *ids),
            )
        else:
            cursor = self.conn.execute(
                f"UPDATE {self.table} SET state = 'PENDING', attempts = 0, next_attempt_at = ?, "
                "last_error = NULL, updated_at = ? WHERE state = 'FAILED'",
                (stamp, stamp),
            )
        return int(cursor.rowcount)
