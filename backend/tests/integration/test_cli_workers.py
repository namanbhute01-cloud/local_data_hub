from __future__ import annotations

import hashlib
import io
import json
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from ldh import cli
from ldh.db.connection import connect, write_tx
from ldh.services import auth_service, jobs, status as status_service
from ldh.services import sources as sources_service
from ldh.services.errors import LDHError
from ldh.services.object_store import ObjectStore
from ldh.util import iso_now, to_iso, utcnow
from ldh.workers.maintenance import perform_housekeeping, run_maintenance_worker
from tests.conftest import OWNER_PASSWORD, OWNER_USERNAME, make_settings, run_once_maintenance
from tests.helpers import ingest, make_jpeg_bytes, make_manifest


def run_cli(argv: list[str], capsys, monkeypatch=None, stdin: str | None = None) -> tuple[int, str, str]:
    if stdin is not None:
        assert monkeypatch is not None
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    # Discard any log output emitted by earlier in-process API/TestClient calls.
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    captured = capsys.readouterr()
    return int(exc.value.code), captured.out, captured.err


def _json_out(out: str) -> dict:
    return json.loads(out)


# ---------------------------------------------------------------------------
# CLI bootstrap / administration lifecycle
# ---------------------------------------------------------------------------
def test_cli_full_bootstrap_key_source_asset_backup_restore_lifecycle(tmp_path, capsys, monkeypatch):
    settings = make_settings(tmp_path, min_free_bytes=1024)
    data_dir = str(settings.data_root)
    common = ["--data-dir", data_dir]

    # init creates data dirs and schema.
    code, out, err = run_cli(["init", *common], capsys)
    assert code == 0, err
    info = _json_out(out)
    assert info["status"] == "initialized"
    assert info["schema_version"] == 1
    assert settings.objects_dir.is_dir() and settings.staging_dir.is_dir()

    # status works before any workers (degraded).
    code, out, _err = run_cli(["status", *common], capsys)
    assert code == 0
    readiness = _json_out(out)
    assert readiness["status"] == "degraded"
    assert readiness["checks"]["workers"]["maintenance"]["ok"] is False

    # status on a missing data dir fails cleanly with not_initialized.
    code, out, err = run_cli(["status", "--data-dir", str(tmp_path / "missing")], capsys)
    assert code == 1
    assert _json_out(err)["error"]["code"] == "not_initialized"

    # create-owner via stdin (no default password, no interactive prompt).
    code, out, err = run_cli(
        ["create-owner", *common, "--username", OWNER_USERNAME, "--password-stdin"],
        capsys,
        monkeypatch,
        stdin=OWNER_PASSWORD + "\n",
    )
    assert code == 0, err
    assert _json_out(out)["user"]["username"] == OWNER_USERNAME
    # Weak password is rejected.
    weak_dir = str((tmp_path / "weak").resolve())
    code, _out, err = run_cli(
        ["create-owner", "--data-dir", weak_dir, "--username", "owner", "--password-stdin"],
        capsys,
        monkeypatch,
        stdin="short\n",
    )
    assert code == 1
    assert _json_out(err)["error"]["code"] == "weak_password"

    # Duplicate owner rejected.
    code, _out, err = run_cli(
        ["create-owner", *common, "--username", OWNER_USERNAME, "--password-stdin"],
        capsys,
        monkeypatch,
        stdin=OWNER_PASSWORD + "\n",
    )
    assert code == 1
    assert _json_out(err)["error"]["code"] == "owner_exists"

    conn = connect(settings)
    try:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (OWNER_USERNAME,)).fetchone()
        assert row["password_hash"].startswith("$argon2id$")
        # Change password through CLI and verify old credentials fail, new succeed.
        new_password = "a-new-cli-password-987"
        code, out, err = run_cli(
            ["set-password", *common, "--username", OWNER_USERNAME, "--password-stdin"],
            capsys,
            monkeypatch,
            stdin=new_password + "\n",
        )
        assert code == 0, err
        assert _json_out(out)["status"] == "password_updated"
        with pytest.raises(LDHError) as old_exc:
            auth_service.login(conn, settings, OWNER_USERNAME, OWNER_PASSWORD, ip="127.0.0.1")
        assert old_exc.value.code == "invalid_credentials"
        payload, token = auth_service.login(conn, settings, OWNER_USERNAME, new_password, ip="127.0.0.1")
        assert payload["csrf_token"] and token
        auth_service.logout(conn, auth_service.resolve_session(conn, token), ip="127.0.0.1")
    finally:
        conn.close()

    # Sources and API keys.
    code, out, err = run_cli(
        ["create-source", *common, "--slug", "ingrav", "--name", "INGRAV", "--description", "Evidence producer"],
        capsys,
    )
    assert code == 0, err
    source = _json_out(out)["source"]
    assert source["slug"] == "ingrav" and source["enabled"] is True

    code, out, err = run_cli(["create-key", *common, "--source", "ingrav", "--label", "primary"], capsys)
    assert code == 0, err
    key_info = _json_out(out)
    raw_key = key_info["api_key"]
    cred_id = key_info["credential"]["id"]
    prefix = key_info["credential"]["key_prefix"]
    assert raw_key.startswith(f"ldh_{prefix}_")
    assert key_info["warning"]
    conn = connect(settings)
    try:
        stored = conn.execute("SELECT key_hash FROM api_credentials WHERE id = ?", (cred_id,)).fetchone()["key_hash"]
        assert stored == hashlib.sha256(raw_key.encode()).hexdigest()
        assert raw_key not in json.dumps(dict(conn.execute("SELECT * FROM audit_events").fetchall()[0]))
    finally:
        conn.close()

    code, out, err = run_cli(["create-key", *common, "--source", "does-not-exist"], capsys)
    assert code == 1
    assert _json_out(err)["error"]["code"] == "source_not_found"

    code, out, _err = run_cli(["list-sources", *common], capsys)
    assert code == 0 and "ingrav" in out and "INGRAV" in out
    code, out, _err = run_cli(["list-sources", *common, "--json", "--show-keys"], capsys)
    assert code == 0
    listing = _json_out(out)["items"][0]
    assert listing["slug"] == "ingrav" and listing["active_credentials"] == 1
    assert listing["credentials"][0]["key_prefix"] == prefix
    assert raw_key not in out

    # Ingest an asset using the CLI-created key through the API.
    from fastapi.testclient import TestClient
    from ldh.main import create_app

    app = create_app(settings)
    headers = {"Authorization": f"Bearer {raw_key}"}
    with TestClient(app) as client:
        data = make_jpeg_bytes(color=(12, 34, 56))
        resp, manifest = ingest(client, headers, data, "EV-cli-1")
        assert resp.status_code == 200, resp.text
        asset_id = resp.json()["asset_id"]
        # A placeholder for the expiry test.
        placeholder = client.post(
            "/v1/ingestions",
            json=make_manifest(make_jpeg_bytes(color=(99, 1, 1)), "EV-cli-placeholder"),
            headers=headers,
        )
        assert placeholder.status_code == 201

    # verify-all passes; corrupt object makes it exit 1 and report the issue; restore heals.
    code, out, _err = run_cli(["verify-all", *common], capsys)
    assert code == 0
    summary = _json_out(out)
    assert summary["checked"] == 1 and summary["ready"] == 1
    store = ObjectStore(settings)
    object_path = store.object_path(manifest["sha256"])
    original = object_path.read_bytes()
    object_path.write_bytes(b"corrupted")
    code, out, _err = run_cli(["verify-all", *common], capsys)
    assert code == 1
    summary = _json_out(out)
    assert summary["corrupt"] == 1 and summary["issues"][0]["asset_id"] == asset_id
    object_path.write_bytes(original)
    code, out, _err = run_cli(["verify-all", *common], capsys)
    assert code == 0 and _json_out(out)["ready"] == 1

    # Source disable/enable via CLI affects ingestion.
    code, out, _err = run_cli(["disable-source", *common, "ingrav"], capsys)
    assert code == 0 and _json_out(out)["source"]["enabled"] is False
    with TestClient(create_app(settings)) as client:
        blocked = client.post(
            "/v1/ingestions",
            json=make_manifest(make_jpeg_bytes(color=(5, 5, 5)), "EV-cli-blocked"),
            headers=headers,
        )
        assert blocked.status_code == 403
        assert blocked.json()["error"]["code"] == "source_disabled"
    code, out, _err = run_cli(["enable-source", *common, "ingrav"], capsys)
    assert code == 0 and _json_out(out)["source"]["enabled"] is True

    # Expire an abandoned upload via CLI.
    conn = connect(settings)
    try:
        past = to_iso(utcnow() - timedelta(hours=2))
        with write_tx(conn):
            conn.execute("UPDATE ingestion_uploads SET expires_at = ? WHERE asset_id IN (SELECT asset_id FROM assets WHERE source_asset_id = 'EV-cli-placeholder')", (past,))
    finally:
        conn.close()
    code, out, _err = run_cli(["expire-uploads", *common], capsys)
    assert code == 0
    assert _json_out(out)["expired"] == 1
    conn = connect(settings)
    try:
        assert conn.execute("SELECT COUNT(*) AS c FROM assets").fetchone()["c"] == 1
    finally:
        conn.close()

    # backup -> restore into a fresh directory -> verify-all works there too.
    backup_dest = tmp_path / "cli-backups"
    code, out, err = run_cli(["backup", *common, "--dest", str(backup_dest), "--keep", "2"], capsys)
    assert code == 0, err
    backup_info = _json_out(out)
    backup_dir = Path(backup_info["backup_dir"])
    assert backup_dir.is_dir() and backup_info["assets_count"] == 1
    restored_dir = tmp_path / "restored-data"
    code, out, err = run_cli(["restore", "--data-dir", str(restored_dir), "--from", str(backup_dir)], capsys)
    assert code == 0, err
    restore_info = _json_out(out)
    assert restore_info["integrity"] == "ok"
    assert restore_info["assets"] == 1
    assert restore_info["local_states"] == {"READY": 1, "MISSING": 0, "CORRUPT": 0}
    code, out, err = run_cli(["verify-all", "--data-dir", str(restored_dir)], capsys)
    assert code == 0, err
    assert _json_out(out)["ready"] == 1
    code, out, _err = run_cli(["list-sources", "--data-dir", str(restored_dir), "--json"], capsys)
    assert code == 0
    assert _json_out(out)["items"][0]["asset_count"] == 1

    # Revoke key by prefix: subsequent ingestion is rejected.
    code, out, _err = run_cli(["revoke-key", *common, "--prefix", prefix], capsys)
    assert code == 0
    assert _json_out(out)["credential"]["revoked_at"] is not None
    code, _out, err = run_cli(["revoke-key", *common, "--prefix", "0000000000000000"], capsys)
    assert code == 1 and _json_out(err)["error"]["code"] == "credential_not_found"
    with TestClient(create_app(settings)) as client:
        revoked = client.post(
            "/v1/ingestions",
            json=make_manifest(make_jpeg_bytes(color=(6, 6, 6)), "EV-revoked"),
            headers=headers,
        )
        assert revoked.status_code == 401
        assert revoked.json()["error"]["code"] == "api_key_revoked"

    # drive-auth without OAuth client file fails with a clear operator message.
    code, _out, err = run_cli(["drive-auth", *common], capsys)
    assert code == 1
    assert _json_out(err)["error"]["code"] == "drive_credentials_missing"

    # verify-remote requires Drive enabled; when enabled it queues verification jobs.
    code, _out, err = run_cli(["verify-remote", *common], capsys)
    assert code == 1
    assert _json_out(err)["error"]["code"] == "drive_not_configured"
    conn = connect(settings)
    try:
        with write_tx(conn):
            conn.execute(
                "INSERT INTO asset_locations (asset_id, provider, locator, state, size_bytes, sha256, verified_at, "
                "last_checked_at, created_at, updated_at) VALUES (?, 'google_drive', 'remote-1', 'VERIFIED', ?, ?, ?, ?, ?, ?)",
                (asset_id, len(original), manifest["sha256"], iso_now(), iso_now(), iso_now(), iso_now()),
            )
    finally:
        conn.close()
    monkeypatch.setenv("LDH_DRIVE_ENABLED", "true")
    code, out, err = run_cli(["verify-remote", *common], capsys)
    monkeypatch.delenv("LDH_DRIVE_ENABLED", raising=False)
    assert code == 0, err
    assert _json_out(out)["jobs_queued"] == 1
    conn = connect(settings)
    try:
        job = conn.execute("SELECT * FROM jobs WHERE job_type = 'drive_verify' AND asset_id = ?", (asset_id,)).fetchone()
        assert job is not None and job["state"] == "PENDING"
    finally:
        conn.close()

    # After a maintenance worker heartbeat, CLI status reports ok.
    code = run_maintenance_worker(settings, max_iterations=1, housekeeping_interval_seconds=0.0)
    assert code == 0
    code, out, _err = run_cli(["status", *common], capsys)
    assert code == 0
    assert _json_out(out)["status"] == "ok"


# ---------------------------------------------------------------------------
# Maintenance worker housekeeping and job edge cases
# ---------------------------------------------------------------------------
def test_maintenance_housekeeping_prunes_caches_and_recovers_leases_and_uploads(client, settings, db, ingrav, owner_client):
    # Ingest one image asset.
    resp, manifest = ingest(client, ingrav["headers"], make_jpeg_bytes(color=(31, 41, 51)), "evt-housekeeping")
    asset_id = resp.json()["asset_id"]

    # Expired lease for a thumbnail job is recovered, and an expired upload is removed.
    claimed = jobs.claim_next(db, "dead-maintenance", ("thumbnail",), 0)
    assert claimed is not None
    with write_tx(db):
        db.execute(
            "UPDATE jobs SET lease_expires_at = ? WHERE job_id = ?",
            (to_iso(utcnow().replace(year=2000)), claimed["job_id"]),
        )
    placeholder = client.post(
        "/v1/ingestions",
        json=make_manifest(make_jpeg_bytes(color=(1, 2, 3)), "evt-housekeeping-expired"),
        headers=ingrav["headers"],
    )
    assert placeholder.status_code == 201
    past = to_iso(utcnow() - timedelta(hours=1))
    with write_tx(db):
        db.execute("UPDATE ingestion_uploads SET expires_at = ? WHERE asset_id = ?", (past, placeholder.json()["asset_id"]))

    # Populate thumbnail and remote caches beyond the configured 2 MiB limit.
    thumbs = settings.thumbnails_dir / "aa"
    thumbs.mkdir(parents=True, exist_ok=True)
    old_time = 1_600_000_000
    import os

    for index in range(5):
        p = thumbs / f"old-{index}.jpg"
        p.write_bytes(b"x" * (700 * 1024))
        os.utime(p, (old_time + index, old_time + index))
    remote_dir = settings.remote_cache_dir / "bb"
    remote_dir.mkdir(parents=True, exist_ok=True)
    for index in range(4):
        p = remote_dir / f"remote-{index}.bin"
        p.write_bytes(b"y" * (800 * 1024))
        os.utime(p, (old_time + index, old_time + index))

    outcome = perform_housekeeping(db, settings, ObjectStore(settings), "test-housekeeping")
    assert outcome["leases_recovered"] == 1
    job = db.execute("SELECT * FROM jobs WHERE job_id = ?", (claimed["job_id"],)).fetchone()
    assert job["state"] == "PENDING" and job["lease_owner"] is None
    assert outcome["uploads"]["expired"] == 1
    assert db.execute("SELECT COUNT(*) AS c FROM assets WHERE asset_id = ?", (placeholder.json()["asset_id"],)).fetchone()["c"] == 0
    assert outcome["thumbnails_pruned"][0] >= 1
    remaining_thumb_bytes = sum(p.stat().st_size for p in settings.thumbnails_dir.rglob("*") if p.is_file())
    assert remaining_thumb_bytes <= settings.thumbnail_cache_bytes
    assert outcome["remote_cache_pruned"][0] >= 1
    remaining_remote_bytes = sum(p.stat().st_size for p in settings.remote_cache_dir.rglob("*") if p.is_file())
    assert remaining_remote_bytes <= settings.remote_cache_bytes
    # The asset itself is untouched by cache pruning.
    assert client.get("/v1/assets").json()["total"] == 1


def test_maintenance_integrity_job_and_thumbnail_retry_for_missing_object(client, settings, db, ingrav, owner_client):
    resp, manifest = ingest(client, ingrav["headers"], make_jpeg_bytes(color=(61, 71, 81)), "evt-maint-edge")
    asset_id = resp.json()["asset_id"]
    store = ObjectStore(settings)
    object_path = store.object_path(manifest["sha256"])

    # integrity_check job reports CORRUPT without throwing.
    with write_tx(db):
        integrity_job = jobs.enqueue(db, "integrity_check", asset_id, max_attempts=2, replace=True)
    object_path.write_bytes(b"tampered")
    assert run_once_maintenance(settings, max_jobs=10) >= 1
    job = db.execute("SELECT * FROM jobs WHERE job_id = ?", (integrity_job,)).fetchone()
    assert job["state"] == "DONE"
    assert json.loads(job["result_json"])["state"] == "CORRUPT"
    assert db.execute("SELECT local_state FROM assets WHERE asset_id = ?", (asset_id,)).fetchone()["local_state"] == "CORRUPT"

    # Thumbnail job for a locally missing object retries instead of failing permanently.
    object_path.unlink()
    with write_tx(db):
        db.execute("UPDATE assets SET local_state = 'MISSING', thumbnail_state = 'PENDING' WHERE asset_id = ?", (asset_id,))
        thumb_job = jobs.enqueue(db, "thumbnail", asset_id, max_attempts=2, replace=True)
    assert run_once_maintenance(settings, max_jobs=10) >= 1
    job = db.execute("SELECT * FROM jobs WHERE job_id = ?", (thumb_job,)).fetchone()
    assert job["state"] == "PENDING" and job["attempts"] == 1
    assert job["last_error"] == "local_object_not_ready"
    assert job["available_at"] > iso_now()


def test_worker_heartbeat_staleness_after_fresh_run(settings, client, owner_client, db):
    assert status_service.worker_heartbeat(db, settings, "maintenance")["present"] is False
    assert run_maintenance_worker(settings, max_iterations=1, housekeeping_interval_seconds=60.0) == 0
    fresh = status_service.worker_heartbeat(db, settings, "maintenance")
    assert fresh["present"] is True and fresh["stale"] is False
    assert owner_client.get("/health/ready").json()["status"] == "ok"
    # Make the stored heartbeat stale and confirm readiness degrades.
    now = utcnow()
    from ldh.util import parse_iso

    current = json.loads(db.execute("SELECT value FROM system_state WHERE key = 'worker:heartbeat:maintenance'").fetchone()["value"])
    age = (now - parse_iso(current["last_seen"])).total_seconds()
    # Backdate by writing a heartbeat timestamp beyond the stale threshold.
    current["last_seen"] = to_iso(now - timedelta(seconds=settings.worker_heartbeat_stale_seconds + 10))
    with write_tx(db):
        db.execute(
            "UPDATE system_state SET value = ? WHERE key = 'worker:heartbeat:maintenance'", (json.dumps(current),)
        )
    stale = status_service.worker_heartbeat(db, settings, "maintenance")
    assert stale["stale"] is True
    resp = owner_client.get("/health/ready")
    assert resp.status_code == 200 and resp.json()["status"] == "degraded"
    assert age >= 0  # sanity: heartbeat was in the past
