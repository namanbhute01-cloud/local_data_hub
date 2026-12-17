from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from ldh.db.connection import connect, write_tx
from ldh.main import create_app
from ldh.providers import (
    ProviderAuthError,
    ProviderError,
    ProviderNotConfiguredError,
    RemoteIntegrityError,
    RemoteObject,
)
from ldh.providers.fake import FakeDriveProvider
from ldh.services import auth_service, jobs
from ldh.services import sources as sources_service
from ldh.services.object_store import ObjectStore
from ldh.util import iso_now, to_iso, utcnow
from ldh.workers.drive_sync import run_drive_worker
from tests.conftest import OWNER_PASSWORD, OWNER_USERNAME, make_settings, run_once_drive
from tests.helpers import ingest, make_jpeg_bytes, make_manifest, sha256_bytes


@contextmanager
def drive_env(tmp_path, **overrides):
    """Drive-enabled hub with an authenticated owner and registered INGRAV source."""
    settings = make_settings(tmp_path, drive_enabled=True, **overrides)
    app = create_app(settings)
    with TestClient(app) as client:
        db = connect(settings)
        auth_service.create_owner(db, OWNER_USERNAME, OWNER_PASSWORD)
        source = sources_service.create_source(db, "ingrav", "INGRAV", actor_type="system", actor_id="test")
        credential, key = sources_service.create_credential(
            db, source["id"], label="test", actor_type="system", actor_id="test"
        )
        login = client.post("/v1/auth/login", json={"username": OWNER_USERNAME, "password": OWNER_PASSWORD})
        assert login.status_code == 200
        client.headers.update({"X-CSRF-Token": login.json()["csrf_token"]})
        try:
            yield SimpleNamespace(
                settings=settings,
                app=app,
                client=client,
                db=db,
                source=source,
                credential=credential,
                key=key,
                headers={"Authorization": f"Bearer {key}"},
            )
        finally:
            db.close()


def _asset(db, asset_id: str) -> dict:
    return dict(db.execute("SELECT * FROM assets WHERE asset_id = ?", (asset_id,)).fetchone())


def _job(db, asset_id: str, job_type: str = "drive_upload") -> dict:
    row = db.execute("SELECT * FROM jobs WHERE asset_id = ? AND job_type = ?", (asset_id, job_type)).fetchone()
    return dict(row) if row else {}


def _location(db, asset_id: str, provider: str = "google_drive") -> dict:
    row = db.execute("SELECT * FROM asset_locations WHERE asset_id = ? AND provider = ?", (asset_id, provider)).fetchone()
    return dict(row) if row else {}


def _make_due(db, asset_id: str, job_type: str = "drive_upload") -> None:
    past = to_iso(utcnow().replace(year=2000))
    with write_tx(db):
        db.execute(
            "UPDATE jobs SET available_at = ? WHERE asset_id = ? AND job_type = ?", (past, asset_id, job_type)
        )


def _enqueue_verify(db, asset_id: str) -> str:
    with write_tx(db):
        return jobs.enqueue(db, "drive_verify", asset_id, priority=120, max_attempts=3, replace=True)


# ---------------------------------------------------------------------------
# DRV-005, DRV-007, DRV-008, DRV-017 — happy path upload + verification
# ---------------------------------------------------------------------------
def test_ingestion_queues_drive_upload_and_worker_verifies(tmp_path):
    with drive_env(tmp_path) as env:
        data = make_jpeg_bytes(color=(200, 10, 10))
        resp, manifest = ingest(env.client, env.headers, data, "evt-drive-1")
        assert resp.status_code == 200, resp.text
        asset_id = resp.json()["asset_id"]
        assert _asset(env.db, asset_id)["remote_state"] == "PENDING"
        job = _job(env.db, asset_id)
        assert job["state"] == "PENDING" and job["job_type"] == "drive_upload"
        assert job["max_attempts"] == env.settings.job_max_attempts

        provider = FakeDriveProvider()
        assert run_once_drive(env.settings, provider, max_jobs=1) == 1
        assert provider.put_calls == 1
        assert len(provider.objects) == 1

        asset = _asset(env.db, asset_id)
        assert asset["remote_state"] == "VERIFIED"
        location = _location(env.db, asset_id)
        assert location["state"] == "VERIFIED"
        assert location["locator"] in provider.objects
        assert location["locator"] == "fake_file_1"
        assert location["size_bytes"] == len(data)
        assert location["sha256"] == manifest["sha256"]
        assert location["md5"] == hashlib.md5(data).hexdigest()
        assert location["verified_at"] is not None
        details = json.loads(location["details_json"])
        assert details["verified_via"] == "metadata_md5"
        assert details["parents"] == [provider.root_folder_id]

        job = _job(env.db, asset_id)
        assert job["state"] == "DONE"
        result = json.loads(job["result_json"])
        assert result["remote_id"] == "fake_file_1"
        assert result["md5"] == hashlib.md5(data).hexdigest()
        assert result["verified_via"] == "metadata_md5"

        # Local copy remains untouched; remote deletion is never attempted in v1.
        local_path = ObjectStore(env.settings).object_path(manifest["sha256"])
        assert local_path.read_bytes() == data
        assert provider.delete_calls == 0
        with pytest.raises(NotImplementedError):
            provider.delete("fake_file_1")

        # Owner API exposes remote availability without leaking remote IDs or paths.
        detail = env.client.get(f"/v1/assets/{asset_id}")
        assert detail.status_code == 200
        body = detail.json()
        assert body["remote_state"] == "VERIFIED"
        assert body["summary_state"] == "LOCAL_AND_REMOTE"
        assert body["availability"] == {"local": True, "google_drive": True}
        assert body["integrity"]["remote_verified_at"] is not None
        locations = {loc["provider"]: loc for loc in body["locations"]}
        assert set(locations) == {"local", "google_drive"}
        assert locations["google_drive"]["state"] == "VERIFIED"
        assert "locator" not in locations["google_drive"]
        assert "fake_file_1" not in detail.text
        assert "fake-root-folder" not in detail.text
        assert "fake_file_1" not in env.client.get("/v1/assets").text

        storage = env.client.get("/v1/storage/status").json()
        assert storage["remote"]["drive_enabled"] is True
        assert storage["remote"]["verified"] == 1
        assert storage["remote"]["by_state"]["VERIFIED"] == 1
        assert storage["queue"]["drive_backlog"] == 0

        events = env.client.get("/v1/audit", params={"asset_id": asset_id, "limit": 50}).json()["items"]
        verified_events = [e for e in events if e["event_type"] == "asset.remote_verified"]
        assert len(verified_events) == 1
        assert verified_events[0]["details"]["remote_id"] == "fake_file_1"
        assert verified_events[0]["actor_type"] == "worker"
        assert env.client.get("/v1/overview").json()["totals"]["attention_required"] == 0


def test_replicate_endpoint_requeues_failed_and_is_idempotent(tmp_path):
    with drive_env(tmp_path) as env:
        data = make_jpeg_bytes(color=(190, 20, 20))
        resp, _ = ingest(env.client, env.headers, data, "evt-replicate")
        asset_id = resp.json()["asset_id"]
        original_job_id = _job(env.db, asset_id)["job_id"]

        # Already PENDING: returns queued, does not create a second job row.
        pending = env.client.post(f"/v1/assets/{asset_id}/replicate")
        assert pending.status_code == 202
        assert pending.json()["queued"] is True
        assert pending.json()["remote_state"] == "PENDING"
        assert env.db.execute("SELECT COUNT(*) AS c FROM jobs WHERE asset_id = ? AND job_type = 'drive_upload'", (asset_id,)).fetchone()["c"] == 1
        assert pending.json()["job_id"] == original_job_id

        provider = FakeDriveProvider()
        assert run_once_drive(env.settings, provider) == 1
        assert _asset(env.db, asset_id)["remote_state"] == "VERIFIED"
        done = env.client.post(f"/v1/assets/{asset_id}/replicate")
        assert done.status_code == 202
        assert done.json()["queued"] is False
        assert done.json()["remote_state"] == "VERIFIED"
        assert provider.put_calls == 1

        # Simulate a FAILED replica and re-queue via the endpoint.
        with write_tx(env.db):
            env.db.execute("UPDATE assets SET remote_state = 'FAILED' WHERE asset_id = ?", (asset_id,))
            env.db.execute(
                "UPDATE jobs SET state = 'FAILED', attempts = 3, last_error = 'drive_auth_error', finished_at = ? WHERE job_id = ?",
                (iso_now(), original_job_id),
            )
        requeued = env.client.post(f"/v1/assets/{asset_id}/replicate")
        assert requeued.status_code == 202
        assert requeued.json()["queued"] is True
        assert requeued.json()["remote_state"] == "PENDING"
        job = _job(env.db, asset_id)
        assert job["state"] == "PENDING" and job["attempts"] == 0 and job["last_error"] is None
        events = [e["event_type"] for e in env.client.get("/v1/audit", params={"asset_id": asset_id, "limit": 50}).json()["items"]]
        assert "asset.replication_requested" in events

        assert run_once_drive(env.settings, provider) == 1
        assert _asset(env.db, asset_id)["remote_state"] == "VERIFIED"
        assert provider.put_calls == 2

        # A locally missing object cannot be replicated.
        with write_tx(env.db):
            env.db.execute("UPDATE assets SET local_state = 'MISSING' WHERE asset_id = ?", (asset_id,))
        refused = env.client.post(f"/v1/assets/{asset_id}/replicate")
        assert refused.status_code == 409
        assert refused.json()["error"]["code"] == "local_object_not_ready"
        assert env.client.post("/v1/assets/ldh_000000000000000000000000/replicate").status_code == 404


def test_duplicate_upload_job_on_verified_asset_does_not_reupload(tmp_path):
    with drive_env(tmp_path) as env:
        resp, manifest = ingest(env.client, env.headers, make_jpeg_bytes(color=(180, 30, 30)), "evt-no-reupload")
        asset_id = resp.json()["asset_id"]
        provider = FakeDriveProvider()
        assert run_once_drive(env.settings, provider) == 1
        remote_id = _location(env.db, asset_id)["locator"]
        assert provider.put_calls == 1

        with write_tx(env.db):
            jobs.enqueue(env.db, "drive_upload", asset_id, replace=True)
        due = env.db.execute("SELECT available_at FROM jobs WHERE asset_id = ? AND job_type = 'drive_upload'", (asset_id,)).fetchone()["available_at"]
        assert due <= iso_now()
        assert run_once_drive(env.settings, provider) == 1
        job = _job(env.db, asset_id)
        assert job["state"] == "DONE"
        result = json.loads(job["result_json"])
        assert result["already_verified"] is True
        assert result["remote_id"] == remote_id
        assert provider.put_calls == 1
        assert _asset(env.db, asset_id)["remote_state"] == "VERIFIED"


# ---------------------------------------------------------------------------
# DRV-009, DRV-010, DRV-011, DRV-012 — failure handling and retries
# ---------------------------------------------------------------------------
def test_provider_failure_retries_with_backoff_then_succeeds(tmp_path):
    with drive_env(tmp_path) as env:
        resp, _ = ingest(env.client, env.headers, make_jpeg_bytes(color=(170, 40, 40)), "evt-retry")
        asset_id = resp.json()["asset_id"]
        provider = FakeDriveProvider()
        provider.fail_next_put(
            ProviderError("rate limited", retryable=True, code="drive_rate_limited"),
            ProviderError("server error", retryable=True, code="drive_server_error"),
            ProviderError("still unavailable", retryable=True, code="drive_server_error"),
        )

        assert run_once_drive(env.settings, provider) == 1
        assert _asset(env.db, asset_id)["remote_state"] == "RETRY_WAIT"
        job = _job(env.db, asset_id)
        assert job["state"] == "PENDING" and job["attempts"] == 1
        assert job["lease_owner"] is None and job["last_error"].startswith("drive_rate_limited")
        assert job["available_at"] > iso_now()
        # Not due yet: the worker does not spin on retries.
        assert run_once_drive(env.settings, provider) == 0

        _make_due(env.db, asset_id)
        assert run_once_drive(env.settings, provider) == 1
        job = _job(env.db, asset_id)
        assert job["state"] == "PENDING" and job["attempts"] == 2
        assert job["last_error"].startswith("drive_server_error")
        assert _asset(env.db, asset_id)["remote_state"] == "RETRY_WAIT"

        _make_due(env.db, asset_id)
        assert run_once_drive(env.settings, provider) == 1
        job = _job(env.db, asset_id)
        assert job["state"] == "FAILED" and job["attempts"] == 3 == env.settings.job_max_attempts
        assert job["finished_at"] is not None
        assert _asset(env.db, asset_id)["remote_state"] == "FAILED"
        assert provider.put_calls == 3
        assert env.client.get("/v1/jobs", params={"state": "FAILED", "asset_id": asset_id}).json()["total"] == 1
        detail = env.client.get(f"/v1/assets/{asset_id}").json()
        assert detail["summary_state"] == "ATTENTION_REQUIRED"
        assert detail["availability"] == {"local": True, "google_drive": False}
        # Local copy is unaffected by remote failures.
        assert env.client.get(f"/v1/assets/{asset_id}/content").status_code == 200
        assert env.client.get("/v1/overview").json()["totals"]["attention_required"] == 1

        events = [e for e in env.client.get("/v1/audit", params={"asset_id": asset_id, "limit": 100}).json()["items"]]
        event_types = [e["event_type"] for e in events]
        assert event_types.count("asset.remote_retry_scheduled") == 2
        assert event_types.count("asset.remote_failed") == 1

        # Owner retries the FAILED job and the next attempt succeeds.
        retried = env.client.post(f"/v1/jobs/{job['job_id']}/retry")
        assert retried.status_code == 200
        assert retried.json()["job"]["state"] == "PENDING"
        assert _asset(env.db, asset_id)["remote_state"] == "PENDING"
        assert run_once_drive(env.settings, provider) == 1
        assert _asset(env.db, asset_id)["remote_state"] == "VERIFIED"
        job = _job(env.db, asset_id)
        assert job["state"] == "DONE" and job["attempts"] == 1 and job["last_error"] is None
        assert provider.put_calls == 4


def test_non_retryable_auth_failure_fails_without_retry_loop(tmp_path):
    with drive_env(tmp_path) as env:
        resp, _ = ingest(env.client, env.headers, make_jpeg_bytes(color=(160, 50, 50)), "evt-auth-fail")
        asset_id = resp.json()["asset_id"]
        provider = FakeDriveProvider()
        provider.fail_next_put(ProviderAuthError("token revoked"))
        assert run_once_drive(env.settings, provider) == 1
        job = _job(env.db, asset_id)
        assert job["state"] == "FAILED" and job["attempts"] == 1
        assert job["last_error"].startswith("drive_auth_error")
        assert _asset(env.db, asset_id)["remote_state"] == "FAILED"
        assert run_once_drive(env.settings, provider) == 0
        events = env.client.get("/v1/audit", params={"asset_id": asset_id, "limit": 50}).json()["items"]
        failed = [e for e in events if e["event_type"] == "asset.remote_failed"]
        assert failed[0]["details"]["error_code"] == "drive_auth_error"
        assert provider.objects == {}


def test_missing_provider_fails_drive_job(tmp_path):
    with drive_env(tmp_path) as env:
        resp, _ = ingest(env.client, env.headers, make_jpeg_bytes(color=(150, 60, 60)), "evt-no-provider")
        asset_id = resp.json()["asset_id"]
        assert run_once_drive(env.settings, None) == 1
        job = _job(env.db, asset_id)
        assert job["state"] == "FAILED" and job["attempts"] == 1
        assert job["last_error"].startswith("drive_not_configured")
        assert _asset(env.db, asset_id)["remote_state"] == "FAILED"
        assert env.client.get(f"/v1/assets/{asset_id}/content").status_code == 200


class WrongMd5Provider(FakeDriveProvider):
    """Reports intact bytes but omits/mismatches provider MD5 metadata."""

    def put(self, local_path, *, object_key, mime_type, size_bytes):
        remote = super().put(local_path, object_key=object_key, mime_type=mime_type, size_bytes=size_bytes)
        return RemoteObject(remote.remote_id, remote.name, remote.size_bytes, remote.mime_type, "0" * 32, remote.parents)


class CorruptUploadProvider(FakeDriveProvider):
    """Stores bytes that differ from the local source while keeping the declared size."""

    def put(self, local_path, *, object_key, mime_type, size_bytes):
        remote = super().put(local_path, object_key=object_key, mime_type=mime_type, size_bytes=size_bytes)
        obj = self.objects[remote.remote_id]
        tampered = bytes([obj.data[0] ^ 0xFF]) + obj.data[1:] if obj.data else b"x"
        self.tamper(remote.remote_id, tampered)
        return self.stat(remote.remote_id)


class StatNoMd5Provider(FakeDriveProvider):
    """Metadata lookups never expose an MD5, forcing download + SHA-256 verification."""

    def stat(self, remote_id):
        remote = super().stat(remote_id)
        return RemoteObject(remote.remote_id, remote.name, remote.size_bytes, remote.mime_type, None, remote.parents)


def test_remote_md5_mismatch_falls_back_to_download_and_sha256(tmp_path):
    with drive_env(tmp_path) as env:
        data = make_jpeg_bytes(color=(140, 70, 70))
        resp, manifest = ingest(env.client, env.headers, data, "evt-md5-fallback")
        asset_id = resp.json()["asset_id"]
        provider = WrongMd5Provider()
        assert run_once_drive(env.settings, provider) == 1
        assert _asset(env.db, asset_id)["remote_state"] == "VERIFIED"
        assert provider.download_calls == 1
        result = json.loads(_job(env.db, asset_id)["result_json"])
        assert result["verified_via"] == "download_sha256"
        location = _location(env.db, asset_id)
        assert location["md5"] == hashlib.md5(data).hexdigest()
        assert location["sha256"] == manifest["sha256"]
        assert json.loads(location["details_json"])["verified_via"] == "download_sha256"


def test_corrupt_remote_upload_is_never_marked_verified(tmp_path):
    with drive_env(tmp_path) as env:
        resp, _ = ingest(env.client, env.headers, make_jpeg_bytes(color=(130, 80, 80)), "evt-corrupt-upload")
        asset_id = resp.json()["asset_id"]
        provider = CorruptUploadProvider()
        assert run_once_drive(env.settings, provider) == 1
        job = _job(env.db, asset_id)
        assert job["state"] == "PENDING" and job["attempts"] == 1
        assert job["last_error"].startswith("remote_integrity_mismatch")
        assert _asset(env.db, asset_id)["remote_state"] == "RETRY_WAIT"
        assert _location(env.db, asset_id) == {}
        assert provider.download_calls == 1
        # Exhaust remaining attempts -> FAILED, still never VERIFIED.
        for _ in range(2):
            _make_due(env.db, asset_id)
            run_once_drive(env.settings, provider)
        job = _job(env.db, asset_id)
        assert job["state"] == "FAILED" and job["attempts"] == 3
        assert _asset(env.db, asset_id)["remote_state"] == "FAILED"
        assert _location(env.db, asset_id) == {}
        assert env.client.get(f"/v1/assets/{asset_id}").json()["availability"] == {"local": True, "google_drive": False}


# ---------------------------------------------------------------------------
# DRV-013 / verification jobs
# ---------------------------------------------------------------------------
def test_verify_job_marks_missing_remote_and_replicate_recovers(tmp_path):
    with drive_env(tmp_path) as env:
        data = make_jpeg_bytes(color=(120, 90, 90))
        resp, _ = ingest(env.client, env.headers, data, "evt-remote-missing")
        asset_id = resp.json()["asset_id"]
        provider = FakeDriveProvider()
        assert run_once_drive(env.settings, provider) == 1
        remote_id = _location(env.db, asset_id)["locator"]

        _enqueue_verify(env.db, asset_id)
        provider.remove(remote_id)
        assert run_once_drive(env.settings, provider) == 1
        assert _asset(env.db, asset_id)["remote_state"] == "MISSING"
        assert _location(env.db, asset_id)["state"] == "MISSING"
        assert _asset(env.db, asset_id)["local_state"] == "READY"
        job = _job(env.db, asset_id, "drive_verify")
        assert job["state"] == "DONE"
        assert json.loads(job["result_json"]) == {"state": "MISSING"}
        detail = env.client.get(f"/v1/assets/{asset_id}").json()
        assert detail["summary_state"] == "ATTENTION_REQUIRED"
        assert detail["availability"]["local"] is True and detail["availability"]["google_drive"] is False
        events = [e["event_type"] for e in env.client.get("/v1/audit", params={"asset_id": asset_id, "limit": 100}).json()["items"]]
        assert "asset.remote_missing" in events

        # Owner can re-replicate from the healthy local copy.
        requeued = env.client.post(f"/v1/assets/{asset_id}/replicate")
        assert requeued.status_code == 202 and requeued.json()["queued"] is True
        assert run_once_drive(env.settings, provider) == 1
        assert _asset(env.db, asset_id)["remote_state"] == "VERIFIED"
        assert _location(env.db, asset_id)["state"] == "VERIFIED"
        assert provider.put_calls == 2


def test_verify_job_marks_corrupt_remote_and_recovers_after_restore(tmp_path):
    with drive_env(tmp_path) as env:
        data = make_jpeg_bytes(color=(110, 100, 100))
        resp, _ = ingest(env.client, env.headers, data, "evt-remote-corrupt")
        asset_id = resp.json()["asset_id"]
        provider = FakeDriveProvider()
        assert run_once_drive(env.settings, provider) == 1
        remote_id = _location(env.db, asset_id)["locator"]

        tampered = bytes([data[0] ^ 0xFF]) + data[1:]
        provider.tamper(remote_id, tampered)
        _enqueue_verify(env.db, asset_id)
        assert run_once_drive(env.settings, provider) == 1
        assert _asset(env.db, asset_id)["remote_state"] == "CORRUPT"
        assert _location(env.db, asset_id)["state"] == "CORRUPT"
        job = _job(env.db, asset_id, "drive_verify")
        assert job["state"] == "DONE" and json.loads(job["result_json"]) == {"state": "CORRUPT"}
        detail = env.client.get(f"/v1/assets/{asset_id}").json()
        assert detail["summary_state"] == "ATTENTION_REQUIRED"
        assert env.client.get("/v1/assets", params={"remote_state": "CORRUPT"}).json()["total"] == 1
        events = [e["event_type"] for e in env.client.get("/v1/audit", params={"asset_id": asset_id, "limit": 100}).json()["items"]]
        assert "asset.remote_corrupt" in events
        # Local content still serves the intact original.
        assert env.client.get(f"/v1/assets/{asset_id}/content").content == data

        # Restoring the remote bytes and re-verifying returns the asset to VERIFIED.
        _enqueue_verify(env.db, asset_id)
        provider.tamper(remote_id, data)
        assert run_once_drive(env.settings, provider) == 1
        assert _asset(env.db, asset_id)["remote_state"] == "VERIFIED"
        assert _location(env.db, asset_id)["state"] == "VERIFIED"


def test_verify_job_without_remote_md5_downloads_and_hashes(tmp_path):
    with drive_env(tmp_path) as env:
        data = make_jpeg_bytes(color=(100, 110, 110))
        resp, manifest = ingest(env.client, env.headers, data, "evt-verify-download")
        asset_id = resp.json()["asset_id"]
        provider = StatNoMd5Provider()
        assert run_once_drive(env.settings, provider) == 1
        assert _asset(env.db, asset_id)["remote_state"] == "VERIFIED"
        assert provider.download_calls == 0
        remote_id = _location(env.db, asset_id)["locator"]

        _enqueue_verify(env.db, asset_id)
        assert run_once_drive(env.settings, provider) == 1
        assert _asset(env.db, asset_id)["remote_state"] == "VERIFIED"
        assert provider.download_calls == 1
        assert json.loads(_job(env.db, asset_id, "drive_verify")["result_json"]) == {
            "state": "VERIFIED",
            "verified_via": "download_sha256",
        }
        events = env.client.get("/v1/audit", params={"asset_id": asset_id, "limit": 100}).json()["items"]
        verified = [e for e in events if e["event_type"] == "asset.remote_verified" and e["details"].get("check") == "verify"]
        assert verified[0]["details"]["verified_via"] == "download_sha256"

        tampered = bytes([data[0] ^ 0xFF]) + data[1:]
        provider.tamper(remote_id, tampered)
        _enqueue_verify(env.db, asset_id)
        assert run_once_drive(env.settings, provider) == 1
        assert _asset(env.db, asset_id)["remote_state"] == "CORRUPT"


def test_verify_job_requires_existing_location(tmp_path):
    with drive_env(tmp_path) as env:
        resp, _ = ingest(env.client, env.headers, make_jpeg_bytes(color=(95, 115, 115)), "evt-verify-noloc")
        asset_id = resp.json()["asset_id"]
        # Drop the queued upload so only the verification job runs against a never-replicated asset.
        with write_tx(env.db):
            env.db.execute("DELETE FROM jobs WHERE asset_id = ? AND job_type = 'drive_upload'", (asset_id,))
        _enqueue_verify(env.db, asset_id)
        assert run_once_drive(env.settings, FakeDriveProvider()) == 1
        job = _job(env.db, asset_id, "drive_verify")
        assert job["state"] == "FAILED"
        assert job["last_error"] == "no_remote_replica"


def test_verify_job_retryable_provider_error_schedules_retry(tmp_path):
    with drive_env(tmp_path) as env:
        resp, _ = ingest(env.client, env.headers, make_jpeg_bytes(color=(90, 120, 120)), "evt-verify-retry")
        asset_id = resp.json()["asset_id"]
        provider = FakeDriveProvider()
        assert run_once_drive(env.settings, provider) == 1
        _enqueue_verify(env.db, asset_id)
        provider.fail_next_stat(ProviderError("temporary 503", retryable=True, code="drive_server_error"))
        assert run_once_drive(env.settings, provider) == 1
        job = _job(env.db, asset_id, "drive_verify")
        assert job["state"] == "PENDING" and job["attempts"] == 1
        assert job["last_error"].startswith("drive_server_error")
        assert job["available_at"] > iso_now()
        # A transient re-verification failure never downgrades an already VERIFIED replica.
        assert _asset(env.db, asset_id)["remote_state"] == "VERIFIED"
        events = [e for e in env.client.get("/v1/audit", params={"asset_id": asset_id, "limit": 100}).json()["items"]]
        assert "asset.remote_retry_scheduled" in [e["event_type"] for e in events]


# ---------------------------------------------------------------------------
# DRV-014 / BAK-005 / BAK-006 — remote-only retrieval with cache + integrity
# ---------------------------------------------------------------------------
def test_remote_only_content_served_via_provider_cache_and_verified(tmp_path):
    with drive_env(tmp_path) as env:
        data = make_jpeg_bytes(color=(80, 130, 130))
        resp, manifest = ingest(env.client, env.headers, data, "evt-remote-only")
        asset_id = resp.json()["asset_id"]
        provider = FakeDriveProvider()
        assert run_once_drive(env.settings, provider) == 1
        remote_id = _location(env.db, asset_id)["locator"]
        env.app.state.provider = provider

        store = ObjectStore(env.settings)
        store.object_path(manifest["sha256"]).unlink()
        cache_path = store.remote_cache_path(manifest["sha256"])

        first = env.client.get(f"/v1/assets/{asset_id}/content")
        assert first.status_code == 200, first.text
        assert first.content == data
        assert first.headers["content-type"].startswith("image/jpeg")
        assert first.headers["content-disposition"].startswith("inline;")
        assert first.headers["x-content-type-options"] == "nosniff"
        assert provider.download_calls == 1
        assert cache_path.read_bytes() == data
        assert _asset(env.db, asset_id)["local_state"] == "MISSING"
        detail = env.client.get(f"/v1/assets/{asset_id}").json()
        assert detail["summary_state"] == "REMOTE_ONLY"
        assert detail["availability"] == {"local": False, "google_drive": True}
        assert env.client.get("/v1/assets", params={"summary": "REMOTE_ONLY"}).json()["total"] == 1
        events = [e["event_type"] for e in env.client.get("/v1/audit", params={"asset_id": asset_id, "limit": 100}).json()["items"]]
        assert "asset.local_missing_detected" in events

        # Second request is served from the verified remote cache.
        second = env.client.get(f"/v1/assets/{asset_id}/content?download=1")
        assert second.status_code == 200 and second.content == data
        assert second.headers["content-disposition"].startswith("attachment;")
        assert provider.download_calls == 1

        # Corrupt cache entry is discarded and re-downloaded.
        cache_path.write_bytes(b"tampered-cache")
        third = env.client.get(f"/v1/assets/{asset_id}/content")
        assert third.status_code == 200 and third.content == data
        assert provider.download_calls == 2
        assert cache_path.read_bytes() == data

        # Provider temporarily unavailable: 503 retryable, no bytes leaked, state unchanged.
        cache_path.unlink()
        provider.fail_next_download(ProviderError("network down", retryable=True, code="drive_unavailable"))
        down = env.client.get(f"/v1/assets/{asset_id}/content")
        assert down.status_code == 503
        error = down.json()["error"]
        assert error["code"] == "remote_unavailable" and error["retryable"] is True
        assert error["details"]["provider_code"] == "drive_unavailable"
        assert _asset(env.db, asset_id)["remote_state"] == "VERIFIED"
        assert not cache_path.exists()

        # Remote object missing: 404 and remote state flagged MISSING.
        provider.remove(remote_id)
        gone = env.client.get(f"/v1/assets/{asset_id}/content")
        assert gone.status_code == 404
        assert gone.json()["error"]["code"] == "content_unavailable"
        assert _asset(env.db, asset_id)["remote_state"] == "MISSING"
        assert _location(env.db, asset_id)["state"] == "MISSING"
        events = [e["event_type"] for e in env.client.get("/v1/audit", params={"asset_id": asset_id, "limit": 100}).json()["items"]]
        assert "asset.remote_missing" in events


def test_remote_only_content_tampered_on_download_is_502_and_marks_corrupt(tmp_path):
    with drive_env(tmp_path) as env:
        data = make_jpeg_bytes(color=(70, 140, 140))
        resp, manifest = ingest(env.client, env.headers, data, "evt-remote-bad-bytes")
        asset_id = resp.json()["asset_id"]
        provider = FakeDriveProvider()
        assert run_once_drive(env.settings, provider) == 1
        remote_id = _location(env.db, asset_id)["locator"]
        env.app.state.provider = provider
        store = ObjectStore(env.settings)
        store.object_path(manifest["sha256"]).unlink()
        provider.tamper(remote_id, bytes([data[0] ^ 0xFF]) + data[1:])

        bad = env.client.get(f"/v1/assets/{asset_id}/content")
        assert bad.status_code == 502
        error = bad.json()["error"]
        assert error["code"] == "remote_integrity_failed" and error["retryable"] is False
        assert bad.content != bytes([data[0] ^ 0xFF]) + data[1:]
        assert _asset(env.db, asset_id)["remote_state"] == "CORRUPT"
        assert _location(env.db, asset_id)["state"] == "CORRUPT"
        assert not store.remote_cache_path(manifest["sha256"]).exists()
        events = [e["event_type"] for e in env.client.get("/v1/audit", params={"asset_id": asset_id, "limit": 100}).json()["items"]]
        assert "asset.remote_corrupt" in events


def test_missing_local_without_provider_or_replica_is_404(tmp_path):
    with drive_env(tmp_path) as env:
        data = make_jpeg_bytes(color=(60, 150, 150))
        resp, manifest = ingest(env.client, env.headers, data, "evt-no-remote")
        asset_id = resp.json()["asset_id"]
        # Never replicated, no verified location.
        env.app.state.provider = FakeDriveProvider()
        ObjectStore(env.settings).object_path(manifest["sha256"]).unlink()
        resp = env.client.get(f"/v1/assets/{asset_id}/content")
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "content_unavailable"
        assert _asset(env.db, asset_id)["local_state"] == "MISSING"
        # With no provider configured either, same non-retryable 404.
        env.app.state.provider = None
        resp = env.client.get(f"/v1/assets/{asset_id}/content")
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "content_unavailable"


# ---------------------------------------------------------------------------
# Worker loop, leases, heartbeat
# ---------------------------------------------------------------------------
def test_drive_worker_loop_heartbeat_and_job_processing(tmp_path):
    with drive_env(tmp_path, worker_poll_seconds=0.01) as env:
        resp, _ = ingest(env.client, env.headers, make_jpeg_bytes(color=(50, 160, 160)), "evt-worker-loop")
        asset_id = resp.json()["asset_id"]
        provider = FakeDriveProvider()
        import os

        code = run_drive_worker(env.settings, provider=provider, max_iterations=2)
        assert code == 0
        heartbeat_row = env.db.execute("SELECT value FROM system_state WHERE key = 'worker:heartbeat:drive'").fetchone()
        assert heartbeat_row is not None
        heartbeat = json.loads(heartbeat_row["value"])
        assert heartbeat["pid"] == os.getpid()
        assert heartbeat["drive_enabled"] is True
        assert heartbeat["provider_status"] == "ready"
        assert heartbeat["provider_error"] is None
        assert _asset(env.db, asset_id)["remote_state"] == "VERIFIED"
        ready = env.client.get("/health/ready").json()
        assert ready["checks"]["workers"]["drive"]["ok"] is True
        assert ready["checks"]["workers"]["drive"]["required"] is True
        assert ready["checks"]["workers"]["drive"]["present"] is True


def test_expired_drive_lease_is_recovered_and_processed_once(tmp_path):
    with drive_env(tmp_path) as env:
        resp, _ = ingest(env.client, env.headers, make_jpeg_bytes(color=(40, 170, 170)), "evt-lease")
        asset_id = resp.json()["asset_id"]
        claimed = jobs.claim_next(env.db, "dead-worker", ("drive_upload",), 0)
        assert claimed is not None and claimed["state"] == "LEASED"
        with write_tx(env.db):
            env.db.execute(
                "UPDATE jobs SET lease_expires_at = ? WHERE job_id = ?",
                (to_iso(utcnow().replace(year=2000)), claimed["job_id"]),
            )
        recovered = jobs.recover_expired_leases(env.db, ("drive_upload",))
        assert recovered == 1
        job = _job(env.db, asset_id)
        assert job["state"] == "PENDING" and job["lease_owner"] is None and job["attempts"] == 1

        provider = FakeDriveProvider()
        assert run_once_drive(env.settings, provider) == 1
        assert _asset(env.db, asset_id)["remote_state"] == "VERIFIED"
        job = _job(env.db, asset_id)
        assert job["state"] == "DONE" and job["attempts"] == 2
        assert provider.put_calls == 1


def test_lease_expired_at_max_attempts_fails_job(tmp_path):
    with drive_env(tmp_path) as env:
        resp, _ = ingest(env.client, env.headers, make_jpeg_bytes(color=(41, 171, 171)), "evt-lease-max")
        asset_id = resp.json()["asset_id"]
        claimed = jobs.claim_next(env.db, "dead-worker", ("drive_upload",), 0)
        assert claimed is not None
        with write_tx(env.db):
            env.db.execute(
                "UPDATE jobs SET attempts = max_attempts, lease_expires_at = ? WHERE job_id = ?",
                (to_iso(utcnow().replace(year=2000)), claimed["job_id"]),
            )
        assert jobs.recover_expired_leases(env.db, ("drive_upload",)) == 1
        job = _job(env.db, asset_id)
        assert job["state"] == "FAILED"
        assert "lease expired" in job["last_error"]
