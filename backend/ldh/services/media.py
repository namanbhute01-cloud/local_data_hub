from __future__ import annotations

import logging
import os
import secrets
import sqlite3
from pathlib import Path

from ..config import Settings
from ..db.connection import write_tx
from ..providers import ProviderError, ProviderNotConfiguredError, RemoteNotFoundError, StorageProvider
from ..util import iso_now
from . import audit
from .errors import LDHError
from .object_store import ObjectStore, sha256_file

logger = logging.getLogger(__name__)


def _mark_local_missing(conn: sqlite3.Connection, asset_id: str, previous_state: str) -> None:
    now = iso_now()
    with write_tx(conn):
        conn.execute(
            "UPDATE assets SET local_state = 'MISSING', updated_at = ? WHERE asset_id = ? AND local_state IN ('READY', 'CORRUPT')",
            (now, asset_id),
        )
        conn.execute(
            "UPDATE asset_locations SET state = 'MISSING', last_checked_at = ?, updated_at = ? "
            "WHERE asset_id = ? AND provider = 'local'",
            (now, now, asset_id),
        )
        audit.record(
            conn,
            "asset.local_missing_detected",
            actor_type="system",
            actor_id="media_resolver",
            asset_id=asset_id,
            details={"previous_state": previous_state},
        )


def _mark_remote_state(conn: sqlite3.Connection, asset_id: str, locator: str, new_state: str) -> None:
    now = iso_now()
    with write_tx(conn):
        conn.execute(
            "UPDATE assets SET remote_state = ?, updated_at = ? WHERE asset_id = ? AND remote_state = 'VERIFIED'",
            (new_state, now, asset_id),
        )
        conn.execute(
            "UPDATE asset_locations SET state = ?, last_checked_at = ?, updated_at = ? "
            "WHERE asset_id = ? AND provider = 'google_drive' AND locator = ?",
            (new_state, now, now, asset_id, locator),
        )
        audit.record(
            conn,
            f"asset.remote_{new_state.lower()}",
            actor_type="system",
            actor_id="media_resolver",
            asset_id=asset_id,
            details={"previous_state": "VERIFIED", "state": new_state},
        )


def resolve_content_path(
    conn: sqlite3.Connection,
    settings: Settings,
    store: ObjectStore,
    provider: StorageProvider | None,
    asset_row: dict,
) -> tuple[Path, str]:
    """Resolve bytes for an asset: local store -> remote cache -> remote provider download.

    Returns (path, origin). Raises LDHError when content cannot be served.
    """
    asset_id = asset_row["asset_id"]
    sha256 = asset_row["sha256"]
    expected_size = int(asset_row["size_bytes"])

    # 1) Local object store
    if asset_row["local_state"] == "READY":
        local_path = store.object_path(sha256)
        if local_path.is_file() and not local_path.is_symlink():
            return local_path, "local"
        _mark_local_missing(conn, asset_id, asset_row["local_state"])

    # 2) Local remote-media cache
    cache_path = store.remote_cache_path(sha256)
    if cache_path.is_file() and not cache_path.is_symlink():
        try:
            actual_sha, actual_size = sha256_file(cache_path)
        except OSError:
            actual_sha, actual_size = None, None
        if actual_sha == sha256 and actual_size == expected_size:
            return cache_path, "remote_cache"
        logger.warning("discarding corrupt remote cache entry for %s", asset_id)
        store.remove_file(cache_path, allowed_root=settings.remote_cache_dir)

    # 3) Remote provider (verified location only)
    if provider is None:
        raise LDHError(
            404,
            "content_unavailable",
            "No local copy exists for this asset and no remote provider is configured.",
            retryable=False,
        )
    location = conn.execute(
        "SELECT * FROM asset_locations WHERE asset_id = ? AND provider = ? AND state = 'VERIFIED'",
        (asset_id, provider.name),
    ).fetchone()
    if location is None:
        raise LDHError(
            404,
            "content_unavailable",
            "No local copy exists and there is no verified remote replica for this asset.",
            retryable=False,
        )
    locator = location["locator"]
    tmp = cache_path.with_name(f".{cache_path.name}.{secrets.token_hex(6)}.tmp")
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        if tmp.is_symlink():
            tmp.unlink()
        try:
            provider.download_to(locator, tmp)
        except RemoteNotFoundError:
            _mark_remote_state(conn, asset_id, locator, "MISSING")
            raise LDHError(
                404,
                "content_unavailable",
                "The remote replica is missing and no local copy exists.",
                retryable=False,
            )
        except ProviderNotConfiguredError as exc:
            logger.warning("remote provider not configured for %s: %s", asset_id, exc.code)
            raise LDHError(
                404,
                "content_unavailable",
                "No local copy exists and the remote provider is not configured.",
                retryable=False,
                details={"provider_code": exc.code},
            ) from exc
        except ProviderError as exc:
            logger.warning("remote download failed for %s: %s", asset_id, exc.code)
            raise LDHError(
                503,
                "remote_unavailable",
                "Remote storage is unavailable and no local copy exists.",
                retryable=exc.retryable,
                details={"provider_code": exc.code},
            ) from exc
        try:
            actual_sha, actual_size = sha256_file(tmp)
        except OSError as exc:
            raise LDHError(503, "remote_unavailable", "Failed to read downloaded remote copy.", retryable=True) from exc
        if actual_sha != sha256 or actual_size != expected_size:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:  # pragma: no cover
                pass
            _mark_remote_state(conn, asset_id, locator, "CORRUPT")
            raise LDHError(
                502,
                "remote_integrity_failed",
                "The downloaded remote copy failed SHA-256 verification.",
                retryable=False,
            )
        os.replace(tmp, cache_path)
        try:
            os.chmod(cache_path, 0o640)
        except OSError:  # pragma: no cover
            pass
        ObjectStore.prune_directory(settings.remote_cache_dir, settings.remote_cache_bytes)
        return cache_path, "remote"
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:  # pragma: no cover
            pass
