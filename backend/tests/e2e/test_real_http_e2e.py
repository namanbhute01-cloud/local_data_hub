"""End-to-end tests over real HTTP (uvicorn thread) with the stdlib SDK + outbox.

Covers VALIDATION E2E-01..E2E-04 producer-side scenarios:
  * E2E-01/02: real ingestion via SDK, idempotency, conflict, zero-byte artifact
  * E2E-03: hub offline -> outbox backlog -> hub restart -> idempotent drain
  * E2E-04: multiple producers isolated, including the same source_asset_id
"""

from __future__ import annotations

import socket
import threading
import time
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import uvicorn

from ldh.db.migrations import init_db
from ldh.db.connection import connect, write_tx
from ldh.main import create_app
from ldh.services import auth_service, ingestion as ingestion_service
from ldh.services import sources as sources_service
from ldh.util import to_iso, utcnow
from tests.conftest import OWNER_PASSWORD, OWNER_USERNAME, make_settings
from tests.helpers import make_jpeg_bytes, sha256_bytes

from ldh_client import (
    LDHAPIError,
    LDHClient,
    LDHConflictError,
    LDHConnectionError,
    Outbox,
    build_manifest,
)


# ---------------------------------------------------------------------------
# Real uvicorn helpers
# ---------------------------------------------------------------------------
def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class LiveServer:
    def __init__(self, app, port: int) -> None:
        self.app = app
        self.port = port
        self.base_url = f"http://127.0.0.1:{port}"
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
            access_log=False,
            lifespan="on",
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, name=f"ldh-uvicorn-{port}", daemon=True)

    def start(self) -> "LiveServer":
        self.thread.start()
        deadline = time.monotonic() + 15
        while not self.server.started:
            if not self.thread.is_alive():
                raise RuntimeError("uvicorn server thread exited before startup")
            if time.monotonic() > deadline:
                raise RuntimeError("timed out waiting for uvicorn to start")
            time.sleep(0.02)
        return self

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=15)
        if self.thread.is_alive():  # pragma: no cover - defensive
            raise RuntimeError("uvicorn server did not stop in time")

    def __enter__(self) -> "LiveServer":
        return self.start()

    def __exit__(self, *exc_info: object) -> None:
        self.stop()


@contextmanager
def _owner_http(base_url: str):
    client = httpx.Client(base_url=base_url, timeout=20.0)
    try:
        login = client.post("/v1/auth/login", json={"username": OWNER_USERNAME, "password": OWNER_PASSWORD})
        assert login.status_code == 200, login.text
        client.headers["X-CSRF-Token"] = login.json()["csrf_token"]
        yield client
    finally:
        client.close()


@pytest.fixture
def hub(tmp_path):
    """Provision a real hub data dir with an owner and two producers; start on demand."""
    settings = make_settings(tmp_path)
    init_db(settings)
    conn = connect(settings)
    try:
        auth_service.create_owner(conn, OWNER_USERNAME, OWNER_PASSWORD)
        ingrav = sources_service.create_source(conn, "ingrav", "INGRAV", actor_type="system", actor_id="test")
        ingrav_cred, ingrav_key = sources_service.create_credential(
            conn, ingrav["id"], label="ingrav-cli", actor_type="system", actor_id="test"
        )
        anpr = sources_service.create_source(conn, "anpr_tool", "ANPR Tool", actor_type="system", actor_id="test")
        anpr_cred, anpr_key = sources_service.create_credential(
            conn, anpr["id"], label="anpr-cli", actor_type="system", actor_id="test"
        )
    finally:
        conn.close()

    class HubHandle:
        pass

    handle = HubHandle()
    handle.settings = settings
    handle.owner_key = ingrav_key
    handle.anpr_key = anpr_key
    handle.ingrav = {"source": ingrav, "credential": ingrav_cred, "key": ingrav_key}
    handle.anpr = {"source": anpr, "credential": anpr_cred, "key": anpr_key}
    handle.app = create_app(settings)
    handle.port = _free_port()
    handle.server = None

    def start() -> str:
        handle.server = LiveServer(handle.app, handle.port).start()
        return handle.server.base_url

    def stop() -> None:
        if handle.server is not None:
            handle.server.stop()
            handle.server = None

    def client(key: str, **kwargs) -> LDHClient:
        kwargs.setdefault("max_retries", 1)
        kwargs.setdefault("backoff_base", 0.02)
        kwargs.setdefault("backoff_max", 0.1)
        return LDHClient(f"http://127.0.0.1:{handle.port}", key, **kwargs)

    handle.start = start
    handle.stop = stop
    handle.client = client
    try:
        yield handle
    finally:
        handle.stop()


# ---------------------------------------------------------------------------
# E2E-01, E2E-02 — real HTTP ingestion, idempotency, conflicts, isolation
# ---------------------------------------------------------------------------
def test_real_http_sdk_ingest_idempotency_conflict_and_owner_reads(hub, tmp_path):
    base = hub.start()
    photo = tmp_path / "gate1_truck.jpg"
    photo.write_bytes(make_jpeg_bytes(color=(120, 40, 200)))
    digest = sha256_bytes(photo.read_bytes())

    sdk = hub.client(hub.owner_key, max_retries=0)
    result = sdk.ingest_file(
        photo,
        source_asset_id="EV-00000000000000aa",
        asset_type="vehicle_evidence_image",
        filename="gate1_truck.jpg",
        mime_type="image/jpeg",
        source_record_id="det-42",
        tags=["truck", "gate1"],
        metadata={"camera_id": "CAM01", "confidence": 0.91},
    )
    assert result["state"] == "READY"
    assert result["existing"] is False
    assert result["asset"]["source_app"] == "ingrav"
    asset_id = result["asset_id"]
    upload_id = result["upload_id"]
    assert asset_id.startswith("ldh_") and len(asset_id) == 28
    assert upload_id.startswith("upl_")

    # POST complete is idempotent and merely confirms state.
    confirmed = sdk.complete_ingestion(upload_id)
    assert confirmed["state"] == "READY"
    assert confirmed["existing"] is True
    assert confirmed["upload_id"] == upload_id

    # Repeat the full ingest with identical bytes: same asset, no extra upload.
    again = sdk.ingest_file(
        photo,
        source_asset_id="EV-00000000000000aa",
        asset_type="vehicle_evidence_image",
        filename="gate1_truck.jpg",
        mime_type="image/jpeg",
    )
    assert again["asset_id"] == asset_id
    assert again["existing"] is True
    assert again["state"] == "READY"
    conn = connect(hub.settings)
    try:
        assert conn.execute("SELECT COUNT(*) AS c FROM assets").fetchone()["c"] == 1
        assert conn.execute("SELECT COUNT(*) AS c FROM ingestion_uploads").fetchone()["c"] == 1
    finally:
        conn.close()

    # Changed bytes under a finalized source_asset_id: 409 idempotency_conflict.
    changed = tmp_path / "changed.jpg"
    changed.write_bytes(make_jpeg_bytes(color=(1, 2, 3)))
    with pytest.raises(LDHConflictError) as exc:
        sdk.ingest_file(
            changed,
            source_asset_id="EV-00000000000000aa",
            asset_type="vehicle_evidence_image",
            filename="changed.jpg",
            mime_type="image/jpeg",
        )
    assert exc.value.status_code == 409
    assert exc.value.code == "idempotency_conflict"
    assert exc.value.details["asset_id"] == asset_id
    assert exc.value.details["existing_sha256"] == digest
    assert exc.value.retryable is False

    # Wrong declared checksum on a brand-new asset: 422 checksum_mismatch surfaces cleanly.
    bad_manifest = build_manifest(
        photo, source_asset_id="EV-bad-checksum", asset_type="vehicle_evidence_image"
    )
    bad_manifest["sha256"] = "0" * 64
    with pytest.raises(LDHAPIError) as bad_exc:
        sdk.ingest(bad_manifest, file_path=photo)
    assert bad_exc.value.status_code == 422
    assert bad_exc.value.code == "checksum_mismatch"
    assert bad_exc.value.retryable is False

    # Manifest correction on the unfinalized placeholder succeeds (failed upload was superseded).
    corrected = sdk.ingest_file(
        photo,
        source_asset_id="EV-bad-checksum",
        asset_type="vehicle_evidence_image",
        filename="corrected.jpg",
        mime_type="image/jpeg",
    )
    assert corrected["state"] == "READY"
    assert corrected["asset"]["source_app"] == "ingrav"

    # Zero-byte artifact over real HTTP.
    zero = sdk.ingest(
        build_manifest(
            _write(tmp_path / "zero.bin", b""),
            source_asset_id="EV-zero",
            asset_type="note",
            mime_type="application/octet-stream",
        ),
        data=b"",
    )
    assert zero["state"] == "READY"
    assert zero["asset"]["size_bytes"] == 0

    # Second producer is isolated: same source_asset_id is allowed with different bytes.
    other = tmp_path / "anpr.jpg"
    other.write_bytes(make_jpeg_bytes(color=(9, 200, 9)))
    anpr_client = hub.client(hub.anpr_key, max_retries=0)
    anpr_result = anpr_client.ingest_file(
        other,
        source_asset_id="EV-00000000000000aa",
        asset_type="plate_capture_image",
        metadata={"plate": "KA01AB1234"},
    )
    assert anpr_result["state"] == "READY"
    assert anpr_result["asset_id"] != asset_id
    assert anpr_result["asset"]["source_app"] == "anpr_tool"
    # Cross-source upload handle access is rejected over real HTTP.
    with pytest.raises(LDHAPIError) as cross_exc:
        anpr_client.complete_ingestion(upload_id)
    assert cross_exc.value.status_code == 404
    assert cross_exc.value.code == "upload_not_found"

    # Owner can read everything over HTTP with a real session cookie; anonymous cannot.
    with _owner_http(base) as owner:
        listing = owner.get("/v1/assets", params={"source_app": "ingrav"}).json()
        assert listing["total"] == 3
        detail = owner.get(f"/v1/assets/{asset_id}").json()
        assert detail["source_asset_id"] == "EV-00000000000000aa"
        assert detail["metadata"] == {"camera_id": "CAM01", "confidence": 0.91}
        assert detail["tags"] == ["truck", "gate1"]
        assert detail["sha256"] == digest
        content = owner.get(f"/v1/assets/{asset_id}/content")
        assert content.status_code == 200
        assert content.content == photo.read_bytes()
        assert content.headers["content-type"].startswith("image/jpeg")
        assert content.headers["x-content-type-options"] == "nosniff"
        assert content.headers["content-disposition"].startswith("inline;")
        assert content.headers["etag"] == f'"{digest}"'
        zero_content = owner.get(f"/v1/assets/{zero['asset_id']}/content", params={"download": 1})
        assert zero_content.status_code == 200 and zero_content.content == b""
        assert zero_content.headers["content-disposition"].startswith("attachment;")
        # Unauthenticated request rejected with structured error.
    with httpx.Client(base_url=base, timeout=10.0) as anon:
        denied = anon.get("/v1/assets")
        assert denied.status_code == 401
        assert denied.json()["error"]["code"] == "unauthenticated"
        live = anon.get("/health/live")
        assert live.status_code == 200


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


def test_sdk_surfaces_expired_upload_and_restages(hub, tmp_path):
    hub.start()
    blob = _write(tmp_path / "expire.jpg", make_jpeg_bytes(color=(77, 88, 99)))
    sdk = hub.client(hub.owner_key, max_retries=0)
    manifest = build_manifest(blob, source_asset_id="EV-expire-sdk", asset_type="vehicle_evidence_image")

    # Create an upload, then expire it via the maintenance recovery path before uploading.
    staged = sdk.create_ingestion(manifest)
    assert staged["state"] == "RECEIVING"
    conn = connect(hub.settings)
    try:
        past = to_iso(utcnow() - timedelta(hours=1))
        with write_tx(conn):
            conn.execute(
                "UPDATE ingestion_uploads SET expires_at = ? WHERE upload_id = ?", (past, staged["upload_id"])
            )
        stats = ingestion_service.recover_stale_uploads(conn, hub.settings)
        assert stats["expired"] == 1
    finally:
        conn.close()

    # The old upload handle is gone (404 upload_not_found); a fresh ingest re-stages cleanly.
    with pytest.raises(LDHAPIError) as exc:
        sdk.upload_content(staged["upload_id"], data=blob.read_bytes())
    assert exc.value.status_code == 404
    assert exc.value.code == "upload_not_found"

    fresh = sdk.ingest(manifest, file_path=blob)
    assert fresh["state"] == "READY"
    assert fresh["upload_id"] != staged["upload_id"]

    # A failed upload (e.g. superseded) surfaces 409 upload_not_active for that handle.
    second = sdk.create_ingestion(
        build_manifest(blob, source_asset_id="EV-failed-sdk", asset_type="vehicle_evidence_image")
    )
    conn = connect(hub.settings)
    try:
        with write_tx(conn):
            conn.execute(
                "UPDATE ingestion_uploads SET state = 'FAILED', error_code = 'superseded' WHERE upload_id = ?",
                (second["upload_id"],),
            )
    finally:
        conn.close()
    with pytest.raises(LDHAPIError) as failed_exc:
        sdk.upload_content(second["upload_id"], data=blob.read_bytes())
    assert failed_exc.value.status_code == 409
    assert failed_exc.value.code == "upload_not_active"
    assert failed_exc.value.retryable is False


# ---------------------------------------------------------------------------
# E2E-03, E2E-04 — durable outbox, hub offline/restart, idempotent drain
# ---------------------------------------------------------------------------
def test_outbox_offline_backlog_restart_and_idempotent_drain(hub, tmp_path):
    blobs = tmp_path / "blobs"
    blobs.mkdir()
    outbox_path = tmp_path / "producer_outbox.sqlite3"
    now = utcnow()

    with Outbox(outbox_path) as outbox:
        # Enqueue while the hub is offline (nothing running yet).
        entries = []
        for index in range(3):
            blob = _write(blobs / f"ev{index}.jpg", make_jpeg_bytes(color=(10 + index * 30, 20, 30)))
            key = f"EV-batch-{index}"
            manifest = build_manifest(
                blob,
                source_asset_id=key,
                asset_type="vehicle_evidence_image",
                metadata={"batch": "offline-demo", "index": index},
            )
            row_id = outbox.enqueue(key, manifest, blob, now=now)
            entries.append((row_id, key, blob))
        assert outbox.stats() == {"PENDING": 3, "SENT": 0, "FAILED": 0, "total": 3}

        # Hub is down: drain makes one attempt, schedules backoff, producer not blocked.
        offline_client = LDHClient(
            f"http://127.0.0.1:{hub.port}", hub.owner_key, max_retries=0, timeout=2.0, backoff_base=0.01
        )
        stalled = outbox.drain(offline_client, now=now, backoff_base=30.0, backoff_max=600.0)
        assert stalled == {"processed": 1, "sent": 0, "retried": 1, "failed": 0}
        first = outbox.get(entries[0][0])
        assert first.state == "PENDING" and first.attempts == 1
        assert first.next_attempt_at > to_iso(now)
        assert "LDHConnectionError" in (first.last_error or "")
        # Each offline pass stops after the first transport error; the remaining due
        # items are attempted on subsequent passes.
        for _ in range(2):
            stalled_next = outbox.drain(offline_client, now=now, backoff_base=60.0, backoff_max=600.0)
            assert stalled_next == {"processed": 1, "sent": 0, "retried": 1, "failed": 0}
        # Now all three rows are in backoff: nothing is due.
        assert outbox.stats()["PENDING"] == 3
        assert outbox.drain(offline_client, now=now)["processed"] == 0

        # Hub comes up on the same port.
        hub.start()
        online_client = hub.client(hub.owner_key, max_retries=0)

        # Before backoff elapses, still not due.
        assert outbox.drain(online_client, now=now)["processed"] == 0

        # After backoff elapses, the whole backlog drains successfully.
        later = now + timedelta(minutes=5)
        result = outbox.drain(online_client, now=later, limit=10, backoff_base=30.0, backoff_max=600.0)
        assert result == {"processed": 3, "sent": 3, "retried": 0, "failed": 0}
        assert outbox.stats() == {"PENDING": 0, "SENT": 3, "FAILED": 0, "total": 3}
        for row_id, key, _blob in entries:
            row = outbox.get(row_id)
            assert row.state == "SENT" and row.sent_at is not None
            assert row.upload_id and row.upload_id.startswith("upl_")
            assert row.last_error is None

        # Draining again is a no-op (delivered rows are never resent).
        assert outbox.drain(online_client, now=later + timedelta(minutes=5))["processed"] == 0
        # Re-enqueueing an already-sent key returns the same row without resetting it.
        assert outbox.enqueue(entries[0][1], build_manifest(entries[0][2], source_asset_id=entries[0][1], asset_type="vehicle_evidence_image"), entries[0][2]) == entries[0][0]
        assert outbox.get(entries[0][0]).state == "SENT"

        conn = connect(hub.settings)
        try:
            assert conn.execute("SELECT COUNT(*) AS c FROM assets").fetchone()["c"] == 3
            assert conn.execute("SELECT COUNT(*) AS c FROM ingestion_uploads WHERE state = 'FINALIZED'").fetchone()["c"] == 3
        finally:
            conn.close()

        # Hub goes down again: enqueue one more item while offline, it stays pending after failed drain.
        hub.stop()
        blob4 = _write(blobs / "ev3.jpg", make_jpeg_bytes(color=(200, 200, 10)))
        key4 = "EV-batch-3"
        manifest4 = build_manifest(blob4, source_asset_id=key4, asset_type="vehicle_evidence_image")
        row4 = outbox.enqueue(key4, manifest4, blob4, now=later)
        assert outbox.drain(online_client, now=later, backoff_base=5.0)["retried"] == 1
        assert outbox.get(row4).state == "PENDING"

        # Restart the hub (new process/port) and drain: the new item is delivered idempotently.
        hub.port = _free_port()
        hub.start()
        restarted_client = hub.client(hub.owner_key, max_retries=0)
        final = outbox.drain(restarted_client, now=later + timedelta(hours=1), backoff_base=5.0)
        assert final == {"processed": 1, "sent": 1, "retried": 0, "failed": 0}
        assert outbox.stats()["SENT"] == 4
        assert outbox.get(row4).state == "SENT"

    # Verify via owner HTTP that all four assets exist with exact bytes.
    with _owner_http(hub.server.base_url) as owner:
        listing = owner.get("/v1/assets", params={"q": "EV-batch-"}).json()
        assert listing["total"] == 4
        by_source_id = {item["source_asset_id"]: item for item in listing["items"]}
        assert set(by_source_id) == {"EV-batch-0", "EV-batch-1", "EV-batch-2", "EV-batch-3"}
        for index in range(4):
            item = by_source_id[f"EV-batch-{index}"]
            resp = owner.get(f"/v1/assets/{item['asset_id']}/content")
            assert resp.status_code == 200
            assert resp.content == (blobs / f"ev{index}.jpg").read_bytes()


def test_outbox_second_producer_same_source_asset_id_and_failed_item_recovery(hub, tmp_path):
    hub.start()
    blobs = tmp_path / "blobs"
    blobs.mkdir()
    ingrav_outbox_path = tmp_path / "ingrav_outbox.sqlite3"
    anpr_outbox_path = tmp_path / "anpr_outbox.sqlite3"
    now = utcnow()

    ingrav_blob = _write(blobs / "ingrav.jpg", make_jpeg_bytes(color=(11, 22, 33)))
    anpr_blob = _write(blobs / "anpr.jpg", make_jpeg_bytes(color=(44, 55, 66)))

    with Outbox(ingrav_outbox_path) as ingrav_box, Outbox(anpr_outbox_path) as anpr_box:
        ingrav_box.enqueue(
            "EV-shared",
            build_manifest(ingrav_blob, source_asset_id="EV-shared", asset_type="vehicle_evidence_image"),
            ingrav_blob,
            now=now,
        )
        anpr_box.enqueue(
            "EV-shared",
            build_manifest(anpr_blob, source_asset_id="EV-shared", asset_type="plate_capture_image"),
            anpr_blob,
            now=now,
        )
        assert ingrav_box.drain(hub.client(hub.owner_key, max_retries=0), now=now)["sent"] == 1
        assert anpr_box.drain(hub.client(hub.anpr_key, max_retries=0), now=now)["sent"] == 1

    conn = connect(hub.settings)
    try:
        rows = conn.execute(
            "SELECT a.asset_id, a.source_asset_id, a.sha256, s.slug FROM assets a "
            "JOIN source_apps s ON s.id = a.source_app_id WHERE a.source_asset_id = 'EV-shared' ORDER BY s.slug"
        ).fetchall()
        assert [r["slug"] for r in rows] == ["anpr_tool", "ingrav"]
        assert len({r["asset_id"] for r in rows}) == 2
        assert rows[0]["sha256"] == sha256_bytes(anpr_blob.read_bytes())
        assert rows[1]["sha256"] == sha256_bytes(ingrav_blob.read_bytes())
    finally:
        conn.close()

    # Failed row workflow: permanent validation error -> FAILED; corrected manifest -> retry -> SENT.
    with Outbox(tmp_path / "recovery_outbox.sqlite3") as box:
        bad_blob = _write(blobs / "recover.jpg", make_jpeg_bytes(color=(90, 90, 90)))
        bad_manifest = build_manifest(bad_blob, source_asset_id="EV-recover", asset_type="vehicle_evidence_image")
        bad_manifest["sha256"] = "f" * 64  # mismatches the actual bytes -> 422 checksum_mismatch
        row_id = box.enqueue("EV-recover", bad_manifest, bad_blob, now=now)
        client = hub.client(hub.owner_key, max_retries=0)
        outcome = box.drain(client, now=now)
        assert outcome == {"processed": 1, "sent": 0, "retried": 0, "failed": 1}
        failed = box.get(row_id)
        assert failed.state == "FAILED" and "checksum_mismatch" in (failed.last_error or "")
        assert box.retry_failed() == 1
        assert box.get(row_id).state == "PENDING"

        # Producer corrects the manifest and re-enqueues the same key; delivery then succeeds.
        corrected = build_manifest(bad_blob, source_asset_id="EV-recover", asset_type="vehicle_evidence_image")
        assert box.enqueue("EV-recover", corrected, bad_blob, now=now) == row_id
        outcome = box.drain(client, now=now)
        assert outcome == {"processed": 1, "sent": 1, "retried": 0, "failed": 0}
        assert box.get(row_id).state == "SENT"

        # Missing blob file is marked FAILED without attempting network I/O.
        missing_blob = blobs / "vanished.jpg"
        missing_manifest = {"schema_version": "1.0", "source_asset_id": "EV-ghost"}
        missing_row = box.enqueue("EV-ghost", missing_manifest, missing_blob, now=now)
        outcome = box.drain(client, now=now)
        assert outcome == {"processed": 1, "sent": 0, "retried": 0, "failed": 1}
        ghost = box.get(missing_row)
        assert ghost.state == "FAILED" and "blob_missing" in (ghost.last_error or "")
        # Re-enqueueing a FAILED key resets it to PENDING with fresh attempts.
        assert box.enqueue("EV-ghost", missing_manifest, missing_blob, now=now) == missing_row
        assert box.get(missing_row).state == "PENDING" and box.get(missing_row).attempts == 0


def test_producer_demo_cli_enqueue_and_drain(hub, tmp_path):
    """The reference producer script works end-to-end with the real server."""
    import json as _json
    import subprocess
    import sys

    base = hub.start()
    state_dir = tmp_path / "demo-state"
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": ""}
    enqueue = subprocess.run(
        [sys.executable, "examples/producer_demo.py", "enqueue", "--state-dir", str(state_dir), "--sequence", "7"],
        cwd=str(Path(__file__).resolve().parents[3]),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert enqueue.returncode == 0, enqueue.stderr
    queued = _json.loads(enqueue.stdout)
    assert queued["source_asset_id"] == "demo-7"
    assert queued["outbox"]["PENDING"] == 1

    drain = subprocess.run(
        [
            sys.executable,
            "examples/producer_demo.py",
            "drain",
            "--state-dir",
            str(state_dir),
            "--base-url",
            base,
            "--api-key",
            hub.owner_key,
            "--backoff-base",
            "0.01",
            "--max-retries",
            "1",
        ],
        cwd=str(Path(__file__).resolve().parents[3]),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert drain.returncode == 0, drain.stderr + drain.stdout
    drained = _json.loads(drain.stdout)
    assert drained["drain"]["sent"] == 1
    assert drained["outbox"]["SENT"] == 1

    status = subprocess.run(
        [sys.executable, "examples/producer_demo.py", "status", "--state-dir", str(state_dir)],
        cwd=str(Path(__file__).resolve().parents[3]),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert status.returncode == 0, status.stderr
    assert _json.loads(status.stdout)["rows"][0]["state"] == "SENT"
    # The asset is readable via owner API with the demo metadata.
    with _owner_http(base) as owner:
        asset = owner.get("/v1/assets", params={"q": "demo-7"}).json()["items"][0]
        detail = owner.get(f"/v1/assets/{asset['asset_id']}").json()
        assert detail["metadata"]["producer"] == "examples/producer_demo.py"
        assert detail["metadata"]["sequence"] == 7
        content = owner.get(f"/v1/assets/{asset['asset_id']}/content")
        assert content.status_code == 200
        assert b"source_asset_id=demo-7" in content.content
