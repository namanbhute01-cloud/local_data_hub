from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import signal
import socket
import sqlite3
import threading
import time
from pathlib import Path

from ..config import Settings, get_settings
from ..db.connection import connect, write_tx
from ..db.migrations import init_db
from ..logging_config import configure_logging
from ..providers import (
    ProviderError,
    RemoteIntegrityError,
    RemoteNotFoundError,
    StorageProvider,
    build_provider,
)
from ..services import audit, jobs, status
from ..services.object_store import CHUNK_SIZE, ObjectStore, sha256_file
from ..util import iso_now

logger = logging.getLogger(__name__)

JOB_TYPES = ("drive_upload", "drive_verify")


def md5_file(path: Path) -> str:
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _set_remote_state(conn: sqlite3.Connection, asset_id: str, state: str) -> None:
    now = iso_now()
    with write_tx(conn):
        conn.execute(
            "UPDATE assets SET remote_state = ?, updated_at = ? WHERE asset_id = ? AND remote_state != 'VERIFIED'",
            (state, now, asset_id),
        )


def _handle_provider_failure(
    conn: sqlite3.Connection,
    settings: Settings,
    job: dict,
    worker_id: str,
    asset_id: str,
    exc: ProviderError,
    action: str,
) -> None:
    outcome = jobs.fail_job(
        conn,
        job["job_id"],
        worker_id,
        f"{exc.code}: {exc.message}",
        retryable=exc.retryable,
        base_seconds=settings.job_retry_base_seconds,
        max_seconds=settings.job_retry_max_seconds,
    )
    if outcome["state"] == jobs.JOB_PENDING:
        _set_remote_state(conn, asset_id, "RETRY_WAIT")
        audit.record(
            conn,
            "asset.remote_retry_scheduled",
            actor_type="worker",
            actor_id=worker_id,
            asset_id=asset_id,
            details={
                "job_id": job["job_id"],
                "action": action,
                "error_code": exc.code,
                "attempts": outcome["attempts"],
                "next_attempt_at": outcome["available_at"],
            },
        )
    else:
        _set_remote_state(conn, asset_id, "FAILED")
        audit.record(
            conn,
            "asset.remote_failed",
            actor_type="worker",
            actor_id=worker_id,
            asset_id=asset_id,
            details={
                "job_id": job["job_id"],
                "action": action,
                "error_code": exc.code,
                "attempts": outcome["attempts"],
                "error": exc.message[:300],
            },
        )


def _upload_remote_file(provider: StorageProvider, settings: Settings, dest: Path, remote_id: str) -> None:
    try:
        provider.download_to(remote_id, dest)
    finally:
        pass


def verify_uploaded_remote(
    provider: StorageProvider, settings: Settings, store: ObjectStore, asset: dict, remote
) -> tuple[str, str]:
    """Verify a freshly uploaded remote object. Returns (verified_via, local_md5)."""
    local_path = store.object_path(asset["sha256"])
    local_md5 = md5_file(local_path)
    expected_size = int(asset["size_bytes"])
    if remote.size_bytes == expected_size and remote.md5 and remote.md5.lower() == local_md5:
        return "metadata_md5", local_md5
    # Provider metadata missing or inconsistent: download and verify canonical SHA-256.
    tmp = settings.remote_cache_dir / f".verify-{secrets.token_hex(8)}.tmp"
    try:
        provider.download_to(remote.remote_id, tmp)
        actual_sha, actual_size = sha256_file(tmp)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:  # pragma: no cover
            pass
    if actual_sha == asset["sha256"] and actual_size == expected_size:
        return "download_sha256", local_md5
    raise RemoteIntegrityError(
        "Uploaded remote object failed verification (size/MD5 metadata and downloaded SHA-256 both mismatched)."
    )


def handle_drive_upload(
    conn: sqlite3.Connection,
    settings: Settings,
    store: ObjectStore,
    provider: StorageProvider,
    job: dict,
    worker_id: str,
) -> None:
    job_id = job["job_id"]
    asset_id = job["asset_id"]
    if not asset_id:
        jobs.fail_job(
            conn, job_id, worker_id, "missing_asset_id", retryable=False,
            base_seconds=settings.job_retry_base_seconds, max_seconds=settings.job_retry_max_seconds,
        )
        return
    row = conn.execute("SELECT * FROM assets WHERE asset_id = ?", (asset_id,)).fetchone()
    if row is None:
        jobs.fail_job(
            conn, job_id, worker_id, "asset_not_found", retryable=False,
            base_seconds=settings.job_retry_base_seconds, max_seconds=settings.job_retry_max_seconds,
        )
        return
    asset = dict(row)

    if asset["remote_state"] == "VERIFIED":
        existing = conn.execute(
            "SELECT locator FROM asset_locations WHERE asset_id = ? AND provider = 'google_drive' AND state = 'VERIFIED'",
            (asset_id,),
        ).fetchone()
        jobs.complete_job(conn, job_id, worker_id, {"already_verified": True, "remote_id": existing["locator"] if existing else None})
        return

    if asset["local_state"] != "READY" or not store.has_object(asset["sha256"]):
        jobs.fail_job(
            conn, job_id, worker_id, "local_object_not_ready: local copy is missing or corrupt", retryable=False,
            base_seconds=settings.job_retry_base_seconds, max_seconds=settings.job_retry_max_seconds,
        )
        _set_remote_state(conn, asset_id, "FAILED")
        audit.record(
            conn, "asset.remote_failed", actor_type="worker", actor_id=worker_id, asset_id=asset_id,
            details={"job_id": job_id, "action": "drive_upload", "error_code": "local_object_not_ready"},
        )
        return

    now = iso_now()
    with write_tx(conn):
        conn.execute(
            "UPDATE assets SET remote_state = 'UPLOADING', updated_at = ? WHERE asset_id = ? AND remote_state != 'VERIFIED'",
            (now, asset_id),
        )
    try:
        remote = provider.put(
            store.object_path(asset["sha256"]),
            object_key=asset["sha256"],
            mime_type=asset["mime_type"],
            size_bytes=int(asset["size_bytes"]),
        )
    except ProviderError as exc:
        _handle_provider_failure(conn, settings, job, worker_id, asset_id, exc, "drive_upload")
        return
    except Exception as exc:  # defensive: provider bug should not kill the worker
        logger.exception("unexpected provider exception during upload for %s", asset_id)
        _handle_provider_failure(
            conn, settings, job, worker_id, asset_id,
            ProviderError(f"Unexpected provider failure: {type(exc).__name__}", retryable=True, code="drive_unexpected_error"),
            "drive_upload",
        )
        return

    try:
        verified_via, local_md5 = verify_uploaded_remote(provider, settings, store, asset, remote)
    except ProviderError as exc:
        _handle_provider_failure(conn, settings, job, worker_id, asset_id, exc, "drive_upload_verify")
        return

    now = iso_now()
    with write_tx(conn):
        conn.execute(
            "INSERT INTO asset_locations (asset_id, provider, locator, state, size_bytes, sha256, md5, verified_at, "
            "last_checked_at, details_json, created_at, updated_at) VALUES (?, 'google_drive', ?, 'VERIFIED', ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(asset_id, provider) DO UPDATE SET locator = excluded.locator, state = 'VERIFIED', "
            "size_bytes = excluded.size_bytes, sha256 = excluded.sha256, md5 = excluded.md5, verified_at = excluded.verified_at, "
            "last_checked_at = excluded.last_checked_at, details_json = excluded.details_json, updated_at = excluded.updated_at",
            (
                asset_id,
                remote.remote_id,
                int(asset["size_bytes"]),
                asset["sha256"],
                local_md5,
                now,
                now,
                json.dumps({"verified_via": verified_via, "mime_type": remote.mime_type, "parents": remote.parents[:1]}),
                now,
                now,
            ),
        )
        conn.execute("UPDATE assets SET remote_state = 'VERIFIED', updated_at = ? WHERE asset_id = ?", (now, asset_id))
        audit.record(
            conn, "asset.remote_verified", actor_type="worker", actor_id=worker_id, asset_id=asset_id,
            details={
                "job_id": job_id,
                "remote_id": remote.remote_id,
                "size_bytes": int(asset["size_bytes"]),
                "md5": local_md5,
                "sha256": asset["sha256"],
                "verified_via": verified_via,
            },
        )
        jobs.complete_job(
            conn, job_id, worker_id,
            {"remote_id": remote.remote_id, "size_bytes": int(asset["size_bytes"]), "md5": local_md5, "verified_via": verified_via},
        )


def _verify_existing_remote(
    provider: StorageProvider, settings: Settings, store: ObjectStore, asset: dict, location: dict, remote
) -> str:
    expected_size = int(asset["size_bytes"])
    sha256 = asset["sha256"]
    if remote.size_bytes != expected_size:
        raise RemoteIntegrityError("Remote size does not match the catalogue.")
    local_ok = asset["local_state"] == "READY" and store.has_object(sha256)
    if remote.md5:
        if local_ok:
            if remote.md5.lower() == md5_file(store.object_path(sha256)):
                return "metadata_md5"
        elif location.get("md5") and remote.md5.lower() == location["md5"].lower():
            return "metadata_md5"
        raise RemoteIntegrityError("Remote MD5 does not match the verified local checksum.")
    # No provider checksum available: download and verify the canonical SHA-256.
    tmp = settings.remote_cache_dir / f".verify-{secrets.token_hex(8)}.tmp"
    try:
        provider.download_to(remote.remote_id, tmp)
        actual_sha, actual_size = sha256_file(tmp)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:  # pragma: no cover
            pass
    if actual_sha == sha256 and actual_size == expected_size:
        return "download_sha256"
    raise RemoteIntegrityError("Downloaded remote bytes failed SHA-256 verification.")


def handle_drive_verify(
    conn: sqlite3.Connection,
    settings: Settings,
    store: ObjectStore,
    provider: StorageProvider,
    job: dict,
    worker_id: str,
) -> None:
    job_id = job["job_id"]
    asset_id = job["asset_id"]
    if not asset_id:
        jobs.fail_job(
            conn, job_id, worker_id, "missing_asset_id", retryable=False,
            base_seconds=settings.job_retry_base_seconds, max_seconds=settings.job_retry_max_seconds,
        )
        return
    row = conn.execute("SELECT * FROM assets WHERE asset_id = ?", (asset_id,)).fetchone()
    if row is None:
        jobs.fail_job(
            conn, job_id, worker_id, "asset_not_found", retryable=False,
            base_seconds=settings.job_retry_base_seconds, max_seconds=settings.job_retry_max_seconds,
        )
        return
    asset = dict(row)
    loc_row = conn.execute(
        "SELECT * FROM asset_locations WHERE asset_id = ? AND provider = 'google_drive'", (asset_id,)
    ).fetchone()
    if loc_row is None or not loc_row["locator"]:
        jobs.fail_job(
            conn, job_id, worker_id, "no_remote_replica", retryable=False,
            base_seconds=settings.job_retry_base_seconds, max_seconds=settings.job_retry_max_seconds,
        )
        return
    location = dict(loc_row)
    try:
        remote = provider.stat(location["locator"])
    except RemoteNotFoundError as exc:
        now = iso_now()
        with write_tx(conn):
            conn.execute(
                "UPDATE asset_locations SET state = 'MISSING', last_checked_at = ?, updated_at = ? "
                "WHERE asset_id = ? AND provider = 'google_drive'",
                (now, now, asset_id),
            )
            conn.execute("UPDATE assets SET remote_state = 'MISSING', updated_at = ? WHERE asset_id = ?", (now, asset_id))
            audit.record(
                conn, "asset.remote_missing", actor_type="worker", actor_id=worker_id, asset_id=asset_id,
                details={"job_id": job_id, "locator": location["locator"], "error_code": exc.code},
            )
            jobs.complete_job(conn, job_id, worker_id, {"state": "MISSING"})
        return
    except ProviderError as exc:
        _handle_provider_failure(conn, settings, job, worker_id, asset_id, exc, "drive_verify")
        return

    now = iso_now()
    try:
        verified_via = _verify_existing_remote(provider, settings, store, asset, location, remote)
    except RemoteIntegrityError as exc:
        with write_tx(conn):
            conn.execute(
                "UPDATE asset_locations SET state = 'CORRUPT', last_checked_at = ?, updated_at = ? "
                "WHERE asset_id = ? AND provider = 'google_drive'",
                (now, now, asset_id),
            )
            conn.execute("UPDATE assets SET remote_state = 'CORRUPT', updated_at = ? WHERE asset_id = ?", (now, asset_id))
            audit.record(
                conn, "asset.remote_corrupt", actor_type="worker", actor_id=worker_id, asset_id=asset_id,
                details={"job_id": job_id, "locator": location["locator"], "error": exc.message},
            )
            jobs.complete_job(conn, job_id, worker_id, {"state": "CORRUPT"})
        return
    except ProviderError as exc:
        _handle_provider_failure(conn, settings, job, worker_id, asset_id, exc, "drive_verify")
        return

    with write_tx(conn):
        conn.execute(
            "INSERT INTO asset_locations (asset_id, provider, locator, state, size_bytes, sha256, md5, verified_at, "
            "last_checked_at, details_json, created_at, updated_at) VALUES (?, 'google_drive', ?, 'VERIFIED', ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(asset_id, provider) DO UPDATE SET state = 'VERIFIED', size_bytes = excluded.size_bytes, "
            "md5 = COALESCE(excluded.md5, asset_locations.md5), verified_at = excluded.verified_at, "
            "last_checked_at = excluded.last_checked_at, updated_at = excluded.updated_at",
            (
                asset_id,
                location["locator"],
                remote.size_bytes,
                asset["sha256"],
                remote.md5,
                now,
                now,
                json.dumps({"verified_via": verified_via, "check": "verify"}),
                now,
                now,
            ),
        )
        conn.execute("UPDATE assets SET remote_state = 'VERIFIED', updated_at = ? WHERE asset_id = ?", (now, asset_id))
        audit.record(
            conn, "asset.remote_verified", actor_type="worker", actor_id=worker_id, asset_id=asset_id,
            details={"job_id": job_id, "remote_id": location["locator"], "verified_via": verified_via, "check": "verify"},
        )
        jobs.complete_job(conn, job_id, worker_id, {"state": "VERIFIED", "verified_via": verified_via})


def process_next_drive_job(
    conn: sqlite3.Connection,
    settings: Settings,
    provider: StorageProvider | None,
    worker_id: str,
    store: ObjectStore | None = None,
) -> bool:
    """Claim and process one drive job. Returns True when a job was processed."""
    store = store or ObjectStore(settings)
    job = jobs.claim_next(conn, worker_id, JOB_TYPES, settings.worker_lease_seconds)
    if job is None:
        return False
    if provider is None:
        jobs.fail_job(
            conn, job["job_id"], worker_id, "drive_not_configured", retryable=False,
            base_seconds=settings.job_retry_base_seconds, max_seconds=settings.job_retry_max_seconds,
        )
        if job["asset_id"]:
            _set_remote_state(conn, job["asset_id"], "FAILED")
            audit.record(
                conn, "asset.remote_failed", actor_type="worker", actor_id=worker_id,
                asset_id=job["asset_id"],
                details={"job_id": job["job_id"], "action": job["job_type"], "error_code": "drive_not_configured"},
            )
        return True
    try:
        if job["job_type"] == "drive_upload":
            handle_drive_upload(conn, settings, store, provider, job, worker_id)
        elif job["job_type"] == "drive_verify":
            handle_drive_verify(conn, settings, store, provider, job, worker_id)
        else:  # pragma: no cover - claim filters job types
            jobs.fail_job(
                conn, job["job_id"], worker_id, "unsupported_job_type", retryable=False,
                base_seconds=settings.job_retry_base_seconds, max_seconds=settings.job_retry_max_seconds,
            )
    except Exception as exc:
        logger.exception("unexpected error in drive job %s", job["job_id"])
        jobs.fail_job(
            conn, job["job_id"], worker_id, f"unexpected_error: {type(exc).__name__}", retryable=True,
            base_seconds=settings.job_retry_base_seconds, max_seconds=settings.job_retry_max_seconds,
        )
    return True


def run_drive_worker(
    settings: Settings,
    provider: StorageProvider | None = None,
    *,
    stop_event: threading.Event | None = None,
    max_iterations: int | None = None,
) -> int:
    """Long-running Drive replica worker loop (one upload at a time by default)."""
    configure_logging(settings, "worker-drive")
    init_db(settings)
    stop_event = stop_event or threading.Event()
    worker_id = f"drive-{socket.gethostname()}-{os.getpid()}"
    store = ObjectStore(settings)
    conn = connect(settings)
    recovered = jobs.recover_expired_leases(conn, JOB_TYPES)
    if recovered:
        logger.info("recovered %d expired drive job lease(s) at startup", recovered)
    next_provider_attempt = 0.0
    provider_error: str | None = None
    iterations = 0
    try:
        while not stop_event.is_set():
            now_mono = time.monotonic()
            if settings.drive_enabled and provider is None and now_mono >= next_provider_attempt:
                try:
                    candidate = build_provider(settings, conn=conn, strict=True)
                    if candidate is not None:
                        provider = candidate
                        provider_error = None
                        logger.info("Google Drive provider ready")
                except ProviderError as exc:
                    provider_error = f"{exc.code}: {exc.message}"
                    next_provider_attempt = now_mono + 60.0
                    logger.warning("Google Drive provider unavailable: %s", provider_error)
                except Exception as exc:  # pragma: no cover - network/bootstrap errors
                    provider_error = type(exc).__name__
                    next_provider_attempt = now_mono + 60.0
                    logger.warning("Google Drive provider initialisation failed: %s", provider_error)
            if not settings.drive_enabled:
                provider_state = "disabled"
            elif provider is not None:
                provider_state = "ready"
            else:
                provider_state = "error"
            status.set_state(
                conn,
                "worker:heartbeat:drive",
                {
                    "last_seen": iso_now(),
                    "worker_id": worker_id,
                    "pid": os.getpid(),
                    "service": "drive",
                    "drive_enabled": settings.drive_enabled,
                    "provider_status": provider_state,
                    "provider_error": provider_error,
                },
            )
            processed = False
            if provider is not None:
                processed = process_next_drive_job(conn, settings, provider, worker_id, store)
            iterations += 1
            if max_iterations is not None and iterations >= max_iterations:
                break
            if not processed:
                stop_event.wait(settings.worker_poll_seconds)
    finally:
        conn.close()
    return 0


def main() -> None:
    settings = get_settings()
    stop_event = threading.Event()

    def _handle_signal(_signum, _frame):
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    raise SystemExit(run_drive_worker(settings, stop_event=stop_event))


if __name__ == "__main__":  # pragma: no cover
    main()
