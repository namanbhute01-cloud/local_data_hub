from __future__ import annotations

import logging
import os
import signal
import socket
import sqlite3
import threading
import time

from ..config import Settings, get_settings
from ..db.connection import connect
from ..db.migrations import init_db
from ..logging_config import configure_logging
from ..services import asset_catalogue, ingestion as ingestion_service, jobs, status, thumbnails
from ..services.errors import LDHError
from ..services.object_store import ObjectStore
from ..util import iso_now

logger = logging.getLogger(__name__)

JOB_TYPES = ("thumbnail", "integrity_check")


def _fail_or_complete(conn: sqlite3.Connection, settings: Settings, job: dict, worker_id: str, error: str, *, retryable: bool) -> None:
    jobs.fail_job(
        conn,
        job["job_id"],
        worker_id,
        error,
        retryable=retryable,
        base_seconds=settings.job_retry_base_seconds,
        max_seconds=settings.job_retry_max_seconds,
    )


def execute_maintenance_job(
    conn: sqlite3.Connection, settings: Settings, store: ObjectStore, job: dict, worker_id: str
) -> None:
    job_type = job["job_type"]
    asset_id = job["asset_id"]
    if not asset_id:
        _fail_or_complete(conn, settings, job, worker_id, "missing_asset_id", retryable=False)
        return
    if job_type == "thumbnail":
        state = thumbnails.generate_for_asset(conn, settings, store, asset_id)
        if state in ("READY", "UNAVAILABLE", "FAILED"):
            jobs.complete_job(conn, job["job_id"], worker_id, {"thumbnail_state": state})
        else:
            # Local object not ready yet (e.g. missing); retry later.
            _fail_or_complete(conn, settings, job, worker_id, "local_object_not_ready", retryable=True)
    elif job_type == "integrity_check":
        try:
            result = asset_catalogue.verify_asset_local(
                conn, settings, store, asset_id, actor_type="worker", actor_id=worker_id
            )
        except LDHError as exc:
            _fail_or_complete(conn, settings, job, worker_id, f"{exc.code}: {exc.message}", retryable=False)
            return
        jobs.complete_job(
            conn,
            job["job_id"],
            worker_id,
            {"state": result["state"], "checked_at": result["checked_at"]},
        )
    else:  # pragma: no cover - claim filters job types
        _fail_or_complete(conn, settings, job, worker_id, "unsupported_job_type", retryable=False)


def process_next_maintenance_job(
    conn: sqlite3.Connection,
    settings: Settings,
    store: ObjectStore | None,
    worker_id: str,
) -> bool:
    """Claim and process one maintenance job. Returns True when a job was processed."""
    store = store or ObjectStore(settings)
    job = jobs.claim_next(conn, worker_id, JOB_TYPES, settings.worker_lease_seconds)
    if job is None:
        return False
    try:
        execute_maintenance_job(conn, settings, store, job, worker_id)
    except Exception as exc:
        logger.exception("unexpected error in maintenance job %s", job["job_id"])
        jobs.fail_job(
            conn,
            job["job_id"],
            worker_id,
            f"unexpected_error: {type(exc).__name__}",
            retryable=True,
            base_seconds=settings.job_retry_base_seconds,
            max_seconds=settings.job_retry_max_seconds,
        )
    return True


def perform_housekeeping(conn: sqlite3.Connection, settings: Settings, store: ObjectStore, worker_id: str) -> dict:
    """Lease recovery, stale-upload reconciliation, cache pruning."""
    result: dict = {}
    result["leases_recovered"] = jobs.recover_expired_leases(conn, JOB_TYPES)
    result["uploads"] = ingestion_service.recover_stale_uploads(conn, settings)
    result["thumbnails_pruned"] = thumbnails.prune_thumbnail_cache(settings)
    result["remote_cache_pruned"] = thumbnails.prune_remote_cache(settings)
    return result


def run_maintenance_worker(
    settings: Settings,
    *,
    stop_event: threading.Event | None = None,
    max_iterations: int | None = None,
    housekeeping_interval_seconds: float = 30.0,
) -> int:
    configure_logging(settings, "worker-maintenance")
    init_db(settings)
    stop_event = stop_event or threading.Event()
    worker_id = f"maintenance-{socket.gethostname()}-{os.getpid()}"
    store = ObjectStore(settings)
    conn = connect(settings)
    recovered = jobs.recover_expired_leases(conn, JOB_TYPES)
    if recovered:
        logger.info("recovered %d expired maintenance job lease(s) at startup", recovered)
    last_housekeeping = 0.0
    iterations = 0
    try:
        while not stop_event.is_set():
            status.set_state(
                conn,
                "worker:heartbeat:maintenance",
                {
                    "last_seen": iso_now(),
                    "worker_id": worker_id,
                    "pid": os.getpid(),
                    "service": "maintenance",
                },
            )
            now_mono = time.monotonic()
            if now_mono - last_housekeeping >= housekeeping_interval_seconds:
                try:
                    outcome = perform_housekeeping(conn, settings, store, worker_id)
                    if outcome["uploads"] and any(outcome["uploads"].values()):
                        logger.info("housekeeping upload reconciliation: %s", outcome["uploads"])
                except Exception:
                    logger.exception("housekeeping cycle failed")
                last_housekeeping = now_mono
            processed = process_next_maintenance_job(conn, settings, store, worker_id)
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
    raise SystemExit(run_maintenance_worker(settings, stop_event=stop_event))


if __name__ == "__main__":  # pragma: no cover
    main()
