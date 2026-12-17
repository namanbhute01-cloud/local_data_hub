from __future__ import annotations

import asyncio
import errno
import threading
from pathlib import Path

import pytest
from starlette.requests import ClientDisconnect

from ldh.db.connection import connect, write_tx
from ldh.services import asset_catalogue
from ldh.services import auth_service
from ldh.services import ingestion as ingestion_service
from ldh.services import sources as sources_service
from ldh.services.errors import LDHError, StorageError
from ldh.services.object_store import ObjectStore
from ldh.util import iso_now, to_iso, utcnow
from datetime import timedelta
from tests.helpers import ingest, make_jpeg_bytes, make_manifest, sha256_bytes


# ---------------------------------------------------------------------------
# FS-001/FS-002/FS-003 — interrupted uploads and crash recovery
# ---------------------------------------------------------------------------
def test_interrupted_upload_resets_and_can_be_retried(client, settings, db, ingrav):
    data = make_jpeg_bytes(color=(50, 60, 70))
    created = client.post("/v1/ingestions", json=make_manifest(data, "evt-disconnect"), headers=ingrav["headers"])
    assert created.status_code == 201
    upload_id = created.json()["upload_id"]

    async def failing_chunks():
        yield data[:100]
        raise ClientDisconnect()

    conn = connect(settings)
    try:
        with pytest.raises(LDHError) as exc:
            asyncio.run(
                ingestion_service.receive_upload_content(conn, settings, ingrav["source"], upload_id, failing_chunks(), ip="127.0.0.1")
            )
    finally:
        conn.close()
    assert exc.value.status_code == 408
    assert exc.value.code == "upload_interrupted"
    assert exc.value.retryable is True
    # No partial object is visible, staging is clean, upload is retryable.
    assert not any(p.is_file() for p in settings.objects_dir.rglob("*"))
    assert list(settings.staging_dir.iterdir()) == []
    row = db.execute("SELECT state, error_code, bytes_received FROM ingestion_uploads WHERE upload_id = ?", (upload_id,)).fetchone()
    assert row["state"] == "RECEIVING"
    assert row["error_code"] == "upload_interrupted"
    asset = db.execute("SELECT local_state FROM assets WHERE source_asset_id = 'evt-disconnect'").fetchone()
    assert asset["local_state"] == "RECEIVING"

    # Retrying the same upload succeeds.
    put = client.put(f"/v1/ingestions/{upload_id}/content", content=data, headers=ingrav["headers"])
    assert put.status_code == 200, put.text
    assert put.json()["state"] == "READY"
    assert db.execute("SELECT error_code FROM ingestion_uploads WHERE upload_id = ?", (upload_id,)).fetchone()["error_code"] is None


def test_upload_in_progress_returns_retryable_409(client, settings, db, ingrav):
    data = make_jpeg_bytes(color=(51, 61, 71))
    created = client.post("/v1/ingestions", json=make_manifest(data, "evt-inprogress"), headers=ingrav["headers"])
    upload_id = created.json()["upload_id"]
    with write_tx(db):
        db.execute(
            "UPDATE ingestion_uploads SET state = 'UPLOADING', updated_at = ? WHERE upload_id = ?",
            (iso_now(), upload_id),
        )
    resp = client.put(f"/v1/ingestions/{upload_id}/content", content=data, headers=ingrav["headers"])
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "upload_in_progress"
    assert resp.json()["error"]["retryable"] is True
    assert resp.headers.get("retry-after") == "5"

    # Once the lease is stale, the same upload id can be written again.
    old = to_iso(utcnow() - timedelta(seconds=settings.upload_lease_seconds + 10))
    with write_tx(db):
        db.execute("UPDATE ingestion_uploads SET updated_at = ? WHERE upload_id = ?", (old, upload_id))
    ok = client.put(f"/v1/ingestions/{upload_id}/content", content=data, headers=ingrav["headers"])
    assert ok.status_code == 200
    assert ok.json()["state"] == "READY"


def test_stale_uploading_upload_is_reset_and_staging_removed(client, settings, db, ingrav):
    data = make_jpeg_bytes(color=(52, 62, 72))
    created = client.post("/v1/ingestions", json=make_manifest(data, "evt-stale-reset"), headers=ingrav["headers"])
    upload_id = created.json()["upload_id"]
    upload_row = db.execute("SELECT * FROM ingestion_uploads WHERE upload_id = ?", (upload_id,)).fetchone()
    staging = settings.staging_dir / upload_row["staging_name"]
    staging.write_bytes(data[:10])
    old = to_iso(utcnow() - timedelta(hours=2))
    with write_tx(db):
        db.execute("UPDATE ingestion_uploads SET state = 'UPLOADING', updated_at = ? WHERE upload_id = ?", (old, upload_id))

    stats = ingestion_service.recover_stale_uploads(db, settings, lease_seconds=settings.upload_lease_seconds)
    assert stats["reset"] == 1
    assert not staging.exists()
    row = db.execute("SELECT state, staging_name, bytes_received, error_code FROM ingestion_uploads WHERE upload_id = ?", (upload_id,)).fetchone()
    assert row["state"] == "RECEIVING"
    assert row["staging_name"] != upload_row["staging_name"]
    assert row["bytes_received"] == 0
    assert row["error_code"] is None
    # The recovered upload accepts a fresh PUT.
    ok = client.put(f"/v1/ingestions/{upload_id}/content", content=data, headers=ingrav["headers"])
    assert ok.status_code == 200


def test_crash_after_atomic_rename_is_finalized_on_recovery(client, settings, db, ingrav, owner_client):
    data = make_jpeg_bytes(color=(53, 63, 73))
    digest = sha256_bytes(data)
    created = client.post("/v1/ingestions", json=make_manifest(data, "evt-crash-rename"), headers=ingrav["headers"])
    body = created.json()
    asset_id, upload_id = body["asset_id"], body["upload_id"]
    # Simulate the crash window: object fully verified and moved into the store,
    # upload still UPLOADING and DB not yet finalized.
    store = ObjectStore(settings)
    target = store.object_path(digest)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    old = to_iso(utcnow() - timedelta(hours=2))
    with write_tx(db):
        db.execute("UPDATE ingestion_uploads SET state = 'UPLOADING', updated_at = ? WHERE upload_id = ?", (old, upload_id))

    stats = ingestion_service.recover_stale_uploads(db, settings, lease_seconds=60)
    assert stats["finalized"] == 1
    assert db.execute("SELECT local_state FROM assets WHERE asset_id = ?", (asset_id,)).fetchone()["local_state"] == "READY"
    upload = db.execute("SELECT state, finalized_at FROM ingestion_uploads WHERE upload_id = ?", (upload_id,)).fetchone()
    assert upload["state"] == "FINALIZED" and upload["finalized_at"] is not None
    events = [r["event_type"] for r in db.execute("SELECT event_type FROM audit_events WHERE asset_id = ?", (asset_id,))]
    assert "ingestion.recovered" in events
    # Asset bytes are retrievable and a thumbnail job was queued exactly once.
    assert owner_client.get(f"/v1/assets/{asset_id}/content").content == data
    assert db.execute("SELECT COUNT(*) AS c FROM jobs WHERE asset_id = ? AND job_type = 'thumbnail'", (asset_id,)).fetchone()["c"] == 1

    # A second recovery pass is a no-op.
    again = ingestion_service.recover_stale_uploads(db, settings, lease_seconds=60)
    assert again == {"finalized": 0, "reset": 0, "expired": 0}


def test_app_startup_runs_recovery_and_reconciliation(tmp_path, db):
    from fastapi.testclient import TestClient
    from ldh.db.migrations import init_db
    from ldh.main import create_app
    from tests.conftest import make_settings

    settings = make_settings(tmp_path)
    init_db(settings)
    conn = connect(settings)
    try:
        source = sources_service.create_source(conn, "ingrav", "INGRAV", actor_type="system", actor_id="test")
        _cred, key = sources_service.create_credential(conn, source["id"], label="t", actor_type="system", actor_id="t")
        headers = {"Authorization": f"Bearer {key}"}
    finally:
        conn.close()
    app = create_app(settings)
    with TestClient(app) as c:
        data = make_jpeg_bytes(color=(60, 70, 80))
        created = c.post("/v1/ingestions", json=make_manifest(data, "evt-startup"), headers=headers)
        upload_id = created.json()["upload_id"]
        asset_id = created.json()["asset_id"]
        # Simulate a crash in the window after atomic rename, before the DB commit.
        from ldh.services.object_store import ObjectStore as _Store

        digest = sha256_bytes(data)
        target = _Store(settings).object_path(digest)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        old = to_iso(utcnow() - timedelta(hours=3))
        conn = connect(settings)
        try:
            with write_tx(conn):
                conn.execute("UPDATE ingestion_uploads SET state = 'UPLOADING', updated_at = ? WHERE upload_id = ?", (old, upload_id))
        finally:
            conn.close()

    # Restart API against the same data directory.
    app2 = create_app(settings)
    with TestClient(app2) as c2:
        conn = connect(settings)
        try:
            row = conn.execute("SELECT local_state FROM assets WHERE asset_id = ?", (asset_id,)).fetchone()
            assert row["local_state"] == "READY"
            upload = conn.execute("SELECT state FROM ingestion_uploads WHERE upload_id = ?", (upload_id,)).fetchone()
            assert upload["state"] == "FINALIZED"
        finally:
            conn.close()


def test_expired_placeholder_upload_is_deleted_with_staging(client, settings, db, ingrav):
    data = make_jpeg_bytes(color=(54, 64, 74))
    created = client.post("/v1/ingestions", json=make_manifest(data, "evt-expire"), headers=ingrav["headers"])
    asset_id, upload_id = created.json()["asset_id"], created.json()["upload_id"]
    upload_row = db.execute("SELECT staging_name FROM ingestion_uploads WHERE upload_id = ?", (upload_id,)).fetchone()
    staging = settings.staging_dir / upload_row["staging_name"]
    staging.write_bytes(data[:5])
    past = to_iso(utcnow() - timedelta(hours=1))
    with write_tx(db):
        db.execute("UPDATE ingestion_uploads SET expires_at = ? WHERE upload_id = ?", (past, upload_id))

    stats = ingestion_service.recover_stale_uploads(db, settings)
    assert stats["expired"] == 1
    assert not staging.exists()
    assert db.execute("SELECT COUNT(*) AS c FROM assets WHERE asset_id = ?", (asset_id,)).fetchone()["c"] == 0
    assert db.execute("SELECT COUNT(*) AS c FROM ingestion_uploads WHERE upload_id = ?", (upload_id,)).fetchone()["c"] == 0
    events = [r["event_type"] for r in db.execute("SELECT event_type FROM audit_events")]
    assert "ingestion.expired" in events
    # The placeholder upload is truly gone.
    assert client.put(f"/v1/ingestions/{upload_id}/content", content=data, headers=ingrav["headers"]).status_code == 404


def test_expired_upload_with_verified_object_is_finalized_not_deleted(client, settings, db, ingrav):
    data = make_jpeg_bytes(color=(55, 65, 75))
    digest = sha256_bytes(data)
    created = client.post("/v1/ingestions", json=make_manifest(data, "evt-expire-finalize"), headers=ingrav["headers"])
    asset_id, upload_id = created.json()["asset_id"], created.json()["upload_id"]
    store = ObjectStore(settings)
    target = store.object_path(digest)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    past = to_iso(utcnow() - timedelta(hours=1))
    with write_tx(db):
        db.execute("UPDATE ingestion_uploads SET expires_at = ? WHERE upload_id = ?", (past, upload_id))

    stats = ingestion_service.recover_stale_uploads(db, settings)
    assert stats["finalized"] == 1 and stats["expired"] == 0
    assert db.execute("SELECT local_state FROM assets WHERE asset_id = ?", (asset_id,)).fetchone()["local_state"] == "READY"
    assert target.is_file()


# ---------------------------------------------------------------------------
# FS-008 — disk full handling
# ---------------------------------------------------------------------------
class _NoSpaceFile:
    def __init__(self, real):
        self._real = real

    def write(self, data):
        raise OSError(errno.ENOSPC, "No space left on device")

    def flush(self):
        pass

    def fileno(self):
        return self._real.fileno()

    def close(self):
        self._real.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def test_enospc_during_upload_write_returns_507_and_preserves_existing(client, settings, db, ingrav, monkeypatch):
    good, good_manifest = ingest(client, ingrav["headers"], make_jpeg_bytes(color=(90, 10, 10)), "evt-existing")
    assert good.status_code == 200
    existing_path = settings.objects_dir / good_manifest["sha256"][:2] / good_manifest["sha256"]
    existing_bytes = existing_path.read_bytes()

    data = make_jpeg_bytes(color=(10, 90, 10))
    created = client.post("/v1/ingestions", json=make_manifest(data, "evt-enospc"), headers=ingrav["headers"])
    upload_id = created.json()["upload_id"]
    asset_id = created.json()["asset_id"]

    real_open = open
    import builtins

    def fake_open(file, mode="r", *args, **kwargs):
        handle = real_open(file, mode, *args, **kwargs)
        if isinstance(file, (str, Path)) and str(file).startswith(str(settings.staging_dir)) and "w" in mode:
            return _NoSpaceFile(handle)
        return handle

    monkeypatch.setattr(builtins, "open", fake_open)
    resp = client.put(f"/v1/ingestions/{upload_id}/content", content=data, headers=ingrav["headers"])
    monkeypatch.undo()
    assert resp.status_code == 507
    body = resp.json()["error"]
    assert body["code"] == "storage_full"
    assert body["retryable"] is True
    # No partial object, no staging leftovers, existing object untouched.
    assert list(settings.staging_dir.iterdir()) == []
    assert sorted(p.name for p in settings.objects_dir.rglob("*") if p.is_file()) == [good_manifest["sha256"]]
    assert existing_path.read_bytes() == existing_bytes
    assert db.execute("SELECT local_state FROM assets WHERE asset_id = ?", (asset_id,)).fetchone()["local_state"] == "RECEIVING"
    upload = db.execute("SELECT state, error_code FROM ingestion_uploads WHERE upload_id = ?", (upload_id,)).fetchone()
    assert upload["state"] == "FAILED" and upload["error_code"] == "storage_full"
    events = [r["event_type"] for r in db.execute("SELECT event_type FROM audit_events WHERE asset_id = ?", (asset_id,))]
    assert "ingestion.failed" in events

    # A fresh ingestion for the placeholder creates a new upload and succeeds.
    retry = client.post("/v1/ingestions", json=make_manifest(data, "evt-enospc"), headers=ingrav["headers"])
    assert retry.status_code == 200
    assert retry.json()["upload_id"] != upload_id
    done = client.put(retry.json()["upload_url"], content=data, headers=ingrav["headers"])
    assert done.status_code == 200 and done.json()["state"] == "READY"


def test_enospc_during_commit_staging_returns_507(client, settings, db, ingrav, monkeypatch):
    def fail_commit(self, staging_path, sha256, size):
        raise StorageError("storage_full", "Local storage is full; no data was finalized.", retryable=True)

    data = make_jpeg_bytes(color=(11, 91, 11))
    created = client.post("/v1/ingestions", json=make_manifest(data, "evt-enospc-commit"), headers=ingrav["headers"])
    upload_id, asset_id = created.json()["upload_id"], created.json()["asset_id"]
    monkeypatch.setattr(ObjectStore, "commit_staging", fail_commit)
    resp = client.put(f"/v1/ingestions/{upload_id}/content", content=data, headers=ingrav["headers"])
    monkeypatch.undo()
    assert resp.status_code == 507
    assert resp.json()["error"]["code"] == "storage_full"
    assert resp.json()["error"]["retryable"] is True
    assert not any(p.is_file() for p in settings.objects_dir.rglob("*"))
    assert list(settings.staging_dir.iterdir()) == []
    assert db.execute("SELECT local_state FROM assets WHERE asset_id = ?", (asset_id,)).fetchone()["local_state"] == "RECEIVING"
    assert db.execute("SELECT state, error_code FROM ingestion_uploads WHERE upload_id = ?", (upload_id,)).fetchone()["error_code"] == "storage_full"


# ---------------------------------------------------------------------------
# FS-004/FS-005/FS-006/FS-007/FS-009 — object store safety
# ---------------------------------------------------------------------------
def test_missing_object_marked_on_content_access(client, settings, db, ingrav, owner_client):
    data = make_jpeg_bytes(color=(12, 92, 12))
    resp, manifest = ingest(client, ingrav["headers"], data, "evt-missing-access")
    asset_id = resp.json()["asset_id"]
    path = settings.objects_dir / manifest["sha256"][:2] / manifest["sha256"]
    path.unlink()

    content = owner_client.get(f"/v1/assets/{asset_id}/content")
    assert content.status_code == 404
    assert content.json()["error"]["code"] == "content_unavailable"
    assert db.execute("SELECT local_state FROM assets WHERE asset_id = ?", (asset_id,)).fetchone()["local_state"] == "MISSING"
    events = owner_client.get("/v1/audit", params={"asset_id": asset_id, "limit": 50}).json()["items"]
    types = {e["event_type"] for e in events}
    assert "asset.local_missing_detected" in types
    detail = owner_client.get(f"/v1/assets/{asset_id}").json()
    assert detail["summary_state"] == "ATTENTION_REQUIRED"
    # Thumbnail for missing local image is unavailable (404), not a leak.
    assert owner_client.get(f"/v1/assets/{asset_id}/thumbnail").status_code == 404


def test_startup_reconciliation_flags_removed_objects_and_redetects_restored(tmp_path):
    from fastapi.testclient import TestClient
    from ldh.db.migrations import init_db
    from ldh.main import create_app
    from tests.conftest import make_settings

    settings = make_settings(tmp_path)
    init_db(settings)
    conn = connect(settings)
    try:
        source = sources_service.create_source(conn, "ingrav", "INGRAV", actor_type="system", actor_id="test")
        _cred, key = sources_service.create_credential(conn, source["id"], label="t", actor_type="system", actor_id="t")
        headers = {"Authorization": f"Bearer {key}"}
    finally:
        conn.close()
    app = create_app(settings)
    with TestClient(app) as c:
        data = make_jpeg_bytes(color=(13, 93, 13))
        resp, manifest = ingest(c, headers, data, "evt-reconcile")
        assert resp.status_code == 200
        asset_id = resp.json()["asset_id"]
    path = settings.objects_dir / manifest["sha256"][:2] / manifest["sha256"]
    path.unlink()

    with TestClient(create_app(settings)) as c2:
        conn = connect(settings)
        try:
            assert conn.execute("SELECT local_state FROM assets WHERE asset_id = ?", (asset_id,)).fetchone()["local_state"] == "MISSING"
            events = [r["event_type"] for r in conn.execute("SELECT event_type FROM audit_events WHERE asset_id = ?", (asset_id,))]
            assert "asset.local_state_changed" in events
        finally:
            conn.close()

    # Restoring the bytes and restarting re-detects the verified object.
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    with TestClient(create_app(settings)) as _c3:
        conn = connect(settings)
        try:
            assert conn.execute("SELECT local_state FROM assets WHERE asset_id = ?", (asset_id,)).fetchone()["local_state"] == "READY"
        finally:
            conn.close()


def test_object_store_rejects_symlink_escape_and_bad_staging_names(client, settings, db, ingrav, tmp_path):
    outside = tmp_path / "outside-secret.txt"
    outside.write_bytes(b"OUTSIDE-SECRET")
    store = ObjectStore(settings)
    with pytest.raises(StorageError):
        store.staging_path("../escape.part")
    with pytest.raises(StorageError):
        store.staging_path("not-a-staging-name")
    with pytest.raises(StorageError):
        store.object_path("../" + "a" * 61)

    # Symlink planted at the hash-derived object path is replaced, never followed.
    data = make_jpeg_bytes(color=(14, 94, 14))
    digest = sha256_bytes(data)
    target = store.object_path(digest)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.symlink_to(outside)
    assert store.verify_object(digest, len(data)).state == "CORRUPT"
    _name, staging = store.new_staging()
    staging.write_bytes(data)
    created = store.commit_staging(staging, digest, len(data))
    assert created is True
    assert not target.is_symlink()
    assert target.read_bytes() == data
    assert outside.read_bytes() == b"OUTSIDE-SECRET"
    assert store.verify_object(digest, len(data)).state == "READY"
    # Staging path refuses escape via symlinked staging root content.
    escape_link = settings.staging_dir / ("a" * 32 + ".part")
    escape_link.symlink_to(outside)
    # PUT to a genuinely new upload never reuses an attacker-controlled staging name.
    resp = client.post("/v1/ingestions", json=make_manifest(make_jpeg_bytes(color=(15, 95, 15)), "evt-symlink"), headers=ingrav["headers"])
    assert resp.status_code == 201
    put = client.put(resp.json()["upload_url"], content=make_jpeg_bytes(color=(15, 95, 15)), headers=ingrav["headers"])
    assert put.status_code == 200
    assert outside.read_bytes() == b"OUTSIDE-SECRET"


def test_concurrent_identical_uploads_leave_one_consistent_object(settings, db, client, ingrav, monkeypatch):
    data = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4000  # ~1 MiB deterministic bytes
    digest = sha256_bytes(data)
    created = []
    for index in range(2):
        resp = client.post(
            "/v1/ingestions",
            json=make_manifest(data, f"evt-race-{index}", filename="race.bin", mime_type="application/octet-stream", asset_type="raw_capture"),
            headers=ingrav["headers"],
        )
        assert resp.status_code == 201
        created.append((resp.json()["asset_id"], resp.json()["upload_id"]))

    original_commit = ObjectStore.commit_staging
    barrier = threading.Barrier(2, timeout=10)
    call_count = {"n": 0}
    lock = threading.Lock()

    def synchronized_commit(self, staging_path, sha256, size):
        with lock:
            call_count["n"] += 1
        barrier.wait()
        return original_commit(self, staging_path, sha256, size)

    monkeypatch.setattr(ObjectStore, "commit_staging", synchronized_commit)

    async def chunks():
        # Yield in small pieces so the event loop streams realistically.
        for offset in range(0, len(data), 64 * 1024):
            yield data[offset : offset + 64 * 1024]

    results: list[tuple[str, str]] = []
    errors: list[BaseException] = []

    def worker(asset_id: str, upload_id: str):
        conn = connect(settings)
        try:
            payload, status = asyncio.run(
                ingestion_service.receive_upload_content(conn, settings, ingrav["source"], upload_id, chunks(), ip="127.0.0.1")
            )
            results.append((asset_id, payload["state"]))
        except BaseException as exc:  # pragma: no cover - surfaced by assertion
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=item) for item in created]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors, errors
    assert call_count["n"] == 2
    assert sorted(r[1] for r in results) == ["READY", "READY"]
    paths = [p for p in settings.objects_dir.rglob("*") if p.is_file()]
    assert paths == [settings.objects_dir / digest[:2] / digest]
    assert paths[0].read_bytes() == data
    assert db.execute("SELECT COUNT(*) AS c FROM assets WHERE sha256 = ? AND local_state = 'READY'", (digest,)).fetchone()["c"] == 2
    assert db.execute("SELECT COUNT(*) AS c FROM asset_locations WHERE state = 'READY' AND sha256 = ?", (digest,)).fetchone()["c"] == 2
    assert list(settings.staging_dir.iterdir()) == []
