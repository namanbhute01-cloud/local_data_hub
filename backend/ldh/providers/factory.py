from __future__ import annotations

import logging
import sqlite3

from ..config import Settings
from ..util import iso_now
from . import ProviderNotConfiguredError, StorageProvider

logger = logging.getLogger(__name__)

ROOT_FOLDER_STATE_KEY = "drive:root_folder_id"


def _stored_root_folder(conn: sqlite3.Connection | None) -> str | None:
    if conn is None:
        return None
    try:
        import json

        row = conn.execute("SELECT value FROM system_state WHERE key = ?", (ROOT_FOLDER_STATE_KEY,)).fetchone()
        if row is None:
            return None
        data = json.loads(row["value"])
        folder_id = data.get("folder_id") if isinstance(data, dict) else None
        return folder_id if isinstance(folder_id, str) and folder_id else None
    except Exception:  # pragma: no cover - tolerate missing table during early bootstrap
        return None


def store_root_folder(conn: sqlite3.Connection, folder_id: str) -> None:
    import json

    now = iso_now()
    conn.execute(
        "INSERT INTO system_state (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (ROOT_FOLDER_STATE_KEY, json.dumps({"folder_id": folder_id, "updated_at": now}), now),
    )


def build_provider(
    settings: Settings, *, conn: sqlite3.Connection | None = None, strict: bool = False
) -> StorageProvider | None:
    """Return the configured remote provider, or None when Drive is disabled.

    The app-managed root folder ID is resolved from config first, then from the
    hub database (``drive:root_folder_id``). With ``strict=True`` the folder is
    created/validated immediately and its ID is persisted when a DB connection is given.
    """
    if not settings.drive_enabled:
        return None
    from .google_drive import GoogleDriveProvider

    if not strict and not settings.drive_root_folder_id and not settings.drive_token_file.is_file() and conn is None:
        # No credentials yet: behave as a local-only hub until the operator runs `ldh drive-auth`.
        return None
    if not strict and not settings.drive_token_file.is_file() and _stored_root_folder(conn) is None:
        return None

    configured = settings.drive_root_folder_id or None
    stored = None if configured else _stored_root_folder(conn)
    provider = GoogleDriveProvider(settings, root_folder_id=configured or stored)
    if strict:
        root_id = provider.ensure_root()
        if conn is not None and not configured and not stored:
            store_root_folder(conn, root_id)
            conn.commit() if conn.in_transaction else None
    return provider
