from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ldh.config import Settings
from ldh.db.connection import connect
from ldh.db.migrations import init_db
from ldh.main import create_app
from ldh.services import auth_service
from ldh.services import sources as sources_service
from ldh.workers.drive_sync import run_drive_worker
from ldh.workers.maintenance import run_maintenance_worker

OWNER_USERNAME = "owner"
OWNER_PASSWORD = "correct-horse-battery-staple"


def make_settings(tmp_path: Path, **overrides) -> Settings:
    values = dict(
        env="test",
        data_dir=tmp_path / "data",
        drive_enabled=False,
        thumbnail_cache_bytes=2 * 1024 * 1024,
        remote_cache_bytes=2 * 1024 * 1024,
        login_max_failures=3,
        login_window_seconds=900,
        login_lockout_base_seconds=2,
        login_lockout_max_seconds=8,
        job_retry_base_seconds=1,
        job_retry_max_seconds=4,
        job_max_attempts=3,
        worker_lease_seconds=300,
        worker_heartbeat_stale_seconds=60,
        min_free_bytes=1024,
        upload_expiry_hours=24,
        upload_lease_seconds=3600,
    )
    values.update(overrides)
    return Settings(**values)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path)


@pytest.fixture
def db(settings: Settings):
    init_db(settings)
    conn = connect(settings)
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def app(settings: Settings):
    return create_app(settings)


@pytest.fixture
def client(app):
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def owner_client(client: TestClient, db):
    """Client with an authenticated owner session and CSRF header set."""
    auth_service.create_owner(db, OWNER_USERNAME, OWNER_PASSWORD)
    response = client.post("/v1/auth/login", json={"username": OWNER_USERNAME, "password": OWNER_PASSWORD})
    assert response.status_code == 200, response.text
    csrf = response.json()["csrf_token"]
    client.headers.update({"X-CSRF-Token": csrf})
    return client


@pytest.fixture
def ingrav(db):
    source = sources_service.create_source(db, "ingrav", "INGRAV", actor_type="system", actor_id="test")
    credential, raw_key = sources_service.create_credential(db, source["id"], label="test", actor_type="system", actor_id="test")
    return {
        "source": source,
        "credential": credential,
        "key": raw_key,
        "headers": {"Authorization": f"Bearer {raw_key}"},
    }


@pytest.fixture
def producer2(db):
    source = sources_service.create_source(db, "lab_tools", "Lab Tools", actor_type="system", actor_id="test")
    credential, raw_key = sources_service.create_credential(db, source["id"], label="test", actor_type="system", actor_id="test")
    return {
        "source": source,
        "credential": credential,
        "key": raw_key,
        "headers": {"Authorization": f"Bearer {raw_key}"},
    }


@pytest.fixture
def fixtures_dir(tmp_path: Path) -> Path:
    """Known fixture bundle (VALIDATION §3.2)."""
    from tests.helpers import CSV_BYTES, make_jpeg_bytes, make_pdf_bytes, make_png_bytes, sha256_bytes

    directory = tmp_path / "fixtures"
    directory.mkdir()
    files = {
        "small.jpg": make_jpeg_bytes(),
        "large.jpg": make_jpeg_bytes(size=(320, 240), color=(10, 90, 180), quality=98),
        "sample.png": make_png_bytes(),
        "sample.pdf": make_pdf_bytes(),
        "sample.csv": CSV_BYTES,
        "sample.json": b'{"events": [{"id": 1, "label": "truck"}]}',
        "zero.bin": b"",
    }
    manifest = {}
    for name, data in files.items():
        (directory / name).write_bytes(data)
        manifest[name] = {"size_bytes": len(data), "sha256": sha256_bytes(data)}
    (directory / "fixture_manifest.json").write_text(__import__("json").dumps(manifest, indent=2), encoding="utf-8")
    return directory


def run_once_maintenance(settings: Settings, max_jobs: int = 20) -> int:
    """Process up to max_jobs due maintenance jobs using a unique worker id."""
    import time

    store = None
    processed = 0
    from ldh.services.object_store import ObjectStore
    from ldh.workers.maintenance import process_next_maintenance_job

    store = ObjectStore(settings)
    conn = connect(settings)
    worker_id = "test-maintenance"
    try:
        for _ in range(max_jobs):
            if not process_next_maintenance_job(conn, settings, store, worker_id):
                break
            processed += 1
    finally:
        conn.close()
    return processed


def run_once_drive(settings: Settings, provider, max_jobs: int = 20) -> int:
    from ldh.services.object_store import ObjectStore
    from ldh.workers.drive_sync import process_next_drive_job

    store = ObjectStore(settings)
    conn = connect(settings)
    worker_id = "test-drive"
    processed = 0
    try:
        for _ in range(max_jobs):
            if not process_next_drive_job(conn, settings, provider, worker_id, store):
                break
            processed += 1
    finally:
        conn.close()
    return processed
