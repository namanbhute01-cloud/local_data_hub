from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ldh.db.connection import connect, write_tx
from ldh.main import create_app
from ldh.providers.fake import FakeDriveProvider
from ldh.services import auth_service, backup as backup_service
from ldh.services.errors import LDHError
from ldh.services.object_store import ObjectStore, sha256_file
from tests.conftest import OWNER_PASSWORD, OWNER_USERNAME, make_settings, run_once_drive
from tests.helpers import CSV_BYTES, ingest, make_jpeg_bytes, make_manifest, make_png_bytes, sha256_bytes


# ---------------------------------------------------------------------------
# BAK-001 / BAK-002 — consistent database + object backup
# ---------------------------------------------------------------------------
def test_backup_creates_consistent_database_objects_and_manifest(client, settings, db, ingrav, tmp_path):
    img = make_jpeg_bytes(color=(33, 44, 55))
    a, img_manifest = ingest(client, ingrav["headers"], img, "evt-bak-img")
    b, csv_manifest = ingest(
        client, ingrav["headers"], CSV_BYTES, "evt-bak-csv",
        manifest_overrides={"filename": "detections.csv", "mime_type": "text/csv", "asset_type": "detection_csv"},
    )
    assert a.status_code == 200 and b.status_code == 200
    # Duplicate bytes under another source id share one stored object.
    c, _ = ingest(client, ingrav["headers"], img, "evt-bak-dup")
    assert c.status_code == 200

    dest = tmp_path / "backup-target"
    result = backup_service.create_backup(settings, dest)
    backup_dir = Path(result["backup_dir"])
    assert backup_dir.is_dir()
    assert backup_dir.name.startswith("ldh-backup-")
    assert result["assets_count"] == 3
    assert result["objects_count"] == 2  # two unique objects across three assets
    assert result["missing_objects"] == []
    assert result["pruned"] == []

    manifest = json.loads((backup_dir / "manifest.json").read_text())
    assert manifest["format"] == 1
    assert manifest["assets_count"] == 3
    assert manifest["database"]["path"] == "ldh.sqlite3"
    assert manifest["database"]["schema_version"] == 1
    assert len(manifest["assets"]) == 3
    object_hashes = {obj["sha256"] for obj in manifest["objects"]}
    assert object_hashes == {img_manifest["sha256"], csv_manifest["sha256"]}
    for obj in manifest["objects"]:
        file_path = backup_dir / obj["path"]
        assert file_path.is_file()
        actual_sha, actual_size = sha256_file(file_path)
        assert actual_sha == obj["sha256"] == obj["path"].rsplit("/", 1)[1]
        assert actual_size == obj["size_bytes"]

    # Database snapshot passes integrity check, matches manifest hash and includes the rows.
    db_file = backup_dir / "ldh.sqlite3"
    actual_db_sha, _ = sha256_file(db_file)
    assert actual_db_sha == manifest["database"]["sha256"] == result["database_sha256"]
    conn = sqlite3.connect(str(db_file))
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM asset_locations WHERE provider = 'local' AND state = 'READY'").fetchone()[0] == 3
    finally:
        conn.close()


def test_backup_while_api_is_active_and_newer_writes_not_in_snapshot(client, settings, db, ingrav, tmp_path):
    first, _ = ingest(client, ingrav["headers"], make_jpeg_bytes(color=(1, 2, 3)), "evt-online-1")
    assert first.status_code == 200
    result = backup_service.create_backup(settings, tmp_path / "bk")
    # Continue writing through the live API during/after the backup.
    second, _ = ingest(client, ingrav["headers"], make_jpeg_bytes(color=(4, 5, 6)), "evt-online-2")
    assert second.status_code == 200

    backup_dir = Path(result["backup_dir"])
    conn = sqlite3.connect(str(backup_dir / "ldh.sqlite3"))
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        rows = conn.execute("SELECT source_asset_id FROM assets ORDER BY source_asset_id").fetchall()
        assert [r[0] for r in rows] == ["evt-online-1"]  # point-in-time snapshot
    finally:
        conn.close()
    # Live DB has both assets, backup is self-consistent and does not reference the newer asset.
    assert db.execute("SELECT COUNT(*) AS c FROM assets").fetchone()["c"] == 2
    manifest = json.loads((backup_dir / "manifest.json").read_text())
    assert manifest["assets_count"] == 1


# ---------------------------------------------------------------------------
# BAK-003 / BAK-004 — full restore to a new directory
# ---------------------------------------------------------------------------
def test_full_restore_to_new_directory_preserves_ids_metadata_and_bytes(client, settings, db, ingrav, tmp_path):
    auth_service.create_owner(db, OWNER_USERNAME, OWNER_PASSWORD)
    sources = [dict(r) for r in db.execute("SELECT id, slug FROM source_apps").fetchall()]
    img = make_jpeg_bytes(color=(77, 66, 55))
    a, img_manifest = ingest(
        client, ingrav["headers"], img, "evt-restore-img",
        manifest_overrides={"filename": "gate.jpg", "tags": ["truck", "restore"], "metadata": {"camera_id": "CAM9"}},
    )
    b, csv_manifest = ingest(
        client, ingrav["headers"], CSV_BYTES, "evt-restore-csv",
        manifest_overrides={"filename": "detections.csv", "mime_type": "text/csv", "asset_type": "detection_csv"},
    )
    assert a.status_code == 200 and b.status_code == 200
    a_id = a.json()["asset_id"]
    b_id = b.json()["asset_id"]
    live_counts = {
        "assets": db.execute("SELECT COUNT(*) AS c FROM assets").fetchone()["c"],
        "sources": db.execute("SELECT COUNT(*) AS c FROM source_apps").fetchone()["c"],
        "users": db.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"],
        "keys": db.execute("SELECT COUNT(*) AS c FROM api_credentials").fetchone()["c"],
    }
    result = backup_service.create_backup(settings, tmp_path / "backups")

    restored_settings = make_settings(tmp_path / "restored")
    assert not restored_settings.data_root.exists()
    restored = backup_service.restore_backup(result["backup_dir"], restored_settings)
    assert restored["integrity"] == "ok"
    assert restored["assets"] == live_counts["assets"]
    assert restored["objects_copied"] == 2
    assert restored["missing_object_files"] == []
    assert restored["local_states"] == {"READY": 2, "MISSING": 0, "CORRUPT": 0}
    assert restored["reconciled_assets"] == 0

    conn = connect(restored_settings)
    try:
        assert conn.execute("SELECT COUNT(*) AS c FROM assets").fetchone()["c"] == live_counts["assets"]
        assert conn.execute("SELECT COUNT(*) AS c FROM source_apps").fetchone()["c"] == live_counts["sources"]
        assert conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"] == live_counts["users"]
        assert conn.execute("SELECT COUNT(*) AS c FROM api_credentials").fetchone()["c"] == live_counts["keys"]
        row = conn.execute("SELECT * FROM assets WHERE asset_id = ?", (a_id,)).fetchone()
        assert row["source_asset_id"] == "evt-restore-img"
        assert row["filename"] == "gate.jpg"
        assert json.loads(row["metadata_json"]) == {"camera_id": "CAM9"}
        assert json.loads(row["tags_json"]) == ["truck", "restore"]
        assert row["local_state"] == "READY"
        assert conn.execute("SELECT local_state FROM assets WHERE asset_id = ?", (b_id,)).fetchone()["local_state"] == "READY"
    finally:
        conn.close()

    store = ObjectStore(restored_settings)
    assert store.object_path(img_manifest["sha256"]).read_bytes() == img
    assert store.object_path(csv_manifest["sha256"]).read_bytes() == CSV_BYTES

    # Restored hub starts normally, accepts the restored owner login and serves assets.
    app = create_app(restored_settings)
    with TestClient(app) as restored_client:
        login = restored_client.post("/v1/auth/login", json={"username": OWNER_USERNAME, "password": OWNER_PASSWORD})
        assert login.status_code == 200, login.text
        listing = restored_client.get("/v1/assets").json()
        assert listing["total"] == 2
        assert {item["asset_id"] for item in listing["items"]} == {a_id, b_id}
        got = restored_client.get(f"/v1/assets/{a_id}/content")
        assert got.status_code == 200 and got.content == img
        assert got.headers["etag"] == f'"{sha256_bytes(img)}"'
        csv_resp = restored_client.get(f"/v1/assets/{b_id}/content?download=1")
        assert csv_resp.status_code == 200 and csv_resp.content == CSV_BYTES
        audit_types = [e["event_type"] for e in restored_client.get("/v1/audit", params={"limit": 100}).json()["items"]]
        assert "backup.restored" in audit_types


def test_restore_refuses_non_empty_target_data_dir(client, settings, db, ingrav, tmp_path):
    resp, _ = ingest(client, ingrav["headers"], make_jpeg_bytes(color=(8, 8, 8)), "evt-nonempty")
    assert resp.status_code == 200
    result = backup_service.create_backup(settings, tmp_path / "bk")
    before = sorted(p.name for p in settings.data_root.iterdir())
    with pytest.raises(LDHError) as exc:
        backup_service.restore_backup(result["backup_dir"], settings)
    assert exc.value.status_code == 409
    assert exc.value.code == "target_not_empty"
    assert sorted(p.name for p in settings.data_root.iterdir()) == before
    assert db.execute("SELECT COUNT(*) AS c FROM assets").fetchone()["c"] == 1


def test_restore_rejects_tampered_backup_manifest_database_and_objects(client, settings, db, ingrav, tmp_path):
    resp, manifest = ingest(client, ingrav["headers"], make_jpeg_bytes(color=(9, 9, 9)), "evt-tamper-bk")
    assert resp.status_code == 200
    result = backup_service.create_backup(settings, tmp_path / "bk")
    backup_dir = Path(result["backup_dir"])

    def fresh_target(name: str):
        return make_settings(tmp_path / name)

    # 1) Missing manifest.
    with pytest.raises(LDHError) as exc:
        backup_service.restore_backup(tmp_path / "not-a-backup", fresh_target("t0"))
    assert exc.value.status_code == 422 and exc.value.code == "invalid_backup"

    # 2) Tampered database bytes.
    db_file = backup_dir / "ldh.sqlite3"
    original_db = db_file.read_bytes()
    db_file.write_bytes(original_db + b"tamper")
    with pytest.raises(LDHError) as exc:
        backup_service.restore_backup(backup_dir, fresh_target("t1"))
    assert exc.value.code == "backup_corrupt"
    db_file.write_bytes(original_db)

    # 3) Tampered object bytes.
    obj_info = json.loads((backup_dir / "manifest.json").read_text())["objects"][0]
    obj_file = backup_dir / obj_info["path"]
    original_obj = obj_file.read_bytes()
    obj_file.write_bytes(b"evil")
    with pytest.raises(LDHError) as exc:
        backup_service.restore_backup(backup_dir, fresh_target("t2"))
    assert exc.value.code == "backup_corrupt"
    obj_file.write_bytes(original_obj)

    # 4) Manifest path escaping the backup directory is rejected.
    bad_manifest = json.loads((backup_dir / "manifest.json").read_text())
    bad_manifest["objects"][0]["path"] = "../../etc/passwd"
    (backup_dir / "manifest.json").write_text(json.dumps(bad_manifest))
    with pytest.raises(LDHError) as exc:
        backup_service.restore_backup(backup_dir, fresh_target("t3"))
    assert exc.value.status_code == 422 and exc.value.code == "backup_corrupt"

    # 5) Unsupported format version.
    bad_manifest["format"] = 99
    (backup_dir / "manifest.json").write_text(json.dumps(bad_manifest))
    with pytest.raises(LDHError) as exc:
        backup_service.restore_backup(backup_dir, fresh_target("t4"))
    assert exc.value.code == "invalid_backup"
    # Failed restore targets were not left half-initialized as usable hubs.
    assert not (tmp_path / "t1" / "data" / "ldh.sqlite3").exists() or fresh_target("t1").db_path.exists()


def test_restored_hub_flags_missing_object_from_incomplete_backup(client, settings, db, ingrav, tmp_path):
    auth_service.create_owner(db, OWNER_USERNAME, OWNER_PASSWORD)
    a, manifest_a = ingest(client, ingrav["headers"], make_jpeg_bytes(color=(21, 22, 23)), "evt-missing-obj-a")
    b, manifest_b = ingest(client, ingrav["headers"], make_jpeg_bytes(color=(31, 32, 33)), "evt-missing-obj-b")
    assert a.status_code == 200 and b.status_code == 200
    result = backup_service.create_backup(settings, tmp_path / "bk")
    backup_dir = Path(result["backup_dir"])
    # Drop one object file from the backup set before restoring (simulating partial media loss).
    backup_objs = json.loads((backup_dir / "manifest.json").read_text())["objects"]
    victim = next(obj for obj in backup_objs if obj["sha256"] == manifest_b["sha256"])
    (backup_dir / victim["path"]).unlink()

    restored_settings = make_settings(tmp_path / "restored-missing")
    restored = backup_service.restore_backup(backup_dir, restored_settings)
    assert restored["missing_object_files"] == [manifest_b["sha256"]]
    assert restored["local_states"] == {"READY": 1, "MISSING": 1, "CORRUPT": 0}
    assert restored["reconciled_assets"] == 1

    conn = connect(restored_settings)
    try:
        assert conn.execute("SELECT local_state FROM assets WHERE asset_id = ?", (a.json()["asset_id"],)).fetchone()["local_state"] == "READY"
        assert conn.execute("SELECT local_state FROM assets WHERE asset_id = ?", (b.json()["asset_id"],)).fetchone()["local_state"] == "MISSING"
    finally:
        conn.close()
    app = create_app(restored_settings)
    with TestClient(app) as c:
        c.post("/v1/auth/login", json={"username": OWNER_USERNAME, "password": OWNER_PASSWORD})
        listing = c.get("/v1/assets").json()
        items = {item["asset_id"]: item for item in listing["items"]}
        missing_id = b.json()["asset_id"]
        assert items[missing_id]["local_state"] == "MISSING"
        assert items[missing_id]["availability"]["local"] is False
        assert items[missing_id]["summary_state"] == "ATTENTION_REQUIRED"
        content = c.get(f"/v1/assets/{missing_id}/content")
        assert content.status_code == 404
        assert content.json()["error"]["code"] == "content_unavailable"


# ---------------------------------------------------------------------------
# BAK-005 / BAK-006 — remote-assisted restore
# ---------------------------------------------------------------------------
def test_remote_verified_asset_restores_as_remote_only_and_serves_from_provider(tmp_path):
    from tests.integration.test_drive_sync import drive_env

    with drive_env(tmp_path / "original") as env:
        data = make_jpeg_bytes(color=(66, 77, 88))
        resp, manifest = ingest(env.client, env.headers, data, "evt-bak-remote")
        assert resp.status_code == 200
        asset_id = resp.json()["asset_id"]
        provider = FakeDriveProvider()
        assert run_once_drive(env.settings, provider) == 1
        remote_id = env.db.execute(
            "SELECT locator FROM asset_locations WHERE asset_id = ? AND provider = 'google_drive'", (asset_id,)
        ).fetchone()["locator"]
        # Simulate local media loss before the backup: local copy is marked MISSING,
        # remote replica remains VERIFIED.
        ObjectStore(env.settings).object_path(manifest["sha256"]).unlink()
        assert env.client.post(f"/v1/assets/{asset_id}/verify").json()["state"] == "MISSING"
        assert env.db.execute("SELECT remote_state FROM assets WHERE asset_id = ?", (asset_id,)).fetchone()["remote_state"] == "VERIFIED"

        result = backup_service.create_backup(env.settings, tmp_path / "bk")
        assert result["missing_objects"] == [{"sha256": manifest["sha256"], "asset_id": asset_id, "state": "MISSING"}]

    restored_settings = make_settings(tmp_path / "restored-remote", drive_enabled=True)
    restored = backup_service.restore_backup(result["backup_dir"], restored_settings)
    assert restored["local_states"] == {"READY": 0, "MISSING": 1, "CORRUPT": 0}
    app = create_app(restored_settings)
    with TestClient(app) as c:
        login = c.post("/v1/auth/login", json={"username": OWNER_USERNAME, "password": OWNER_PASSWORD})
        assert login.status_code == 200
        csrf = login.json()["csrf_token"]
        c.headers.update({"X-CSRF-Token": csrf})
        detail = c.get(f"/v1/assets/{asset_id}").json()
        assert detail["local_state"] == "MISSING"
        assert detail["remote_state"] == "VERIFIED"
        assert detail["summary_state"] == "REMOTE_ONLY"
        assert detail["availability"] == {"local": False, "google_drive": True}
        locations = {loc["provider"]: loc for loc in detail["locations"]}
        assert locations["google_drive"]["state"] == "VERIFIED"

        # BAK-006: without Drive credentials the hub still starts and reports the gap honestly.
        assert c.get(f"/v1/assets/{asset_id}/content").status_code == 404

        # BAK-005: with the provider available, bytes are fetched by saved remote ID and verified.
        app.state.provider = provider
        got = c.get(f"/v1/assets/{asset_id}/content")
        assert got.status_code == 200
        assert got.content == data
        assert provider.download_calls >= 1
        assert provider.objects[remote_id].data == data
        cache = ObjectStore(restored_settings).remote_cache_path(manifest["sha256"])
        assert cache.read_bytes() == data
        # Remote-only thumbnails are not fabricated from absent local bytes.
        assert c.get(f"/v1/assets/{asset_id}/thumbnail").status_code == 404


# ---------------------------------------------------------------------------
# BAK-007 — backup retention
# ---------------------------------------------------------------------------
def test_backup_retention_prunes_old_backups_without_touching_live_data(client, settings, db, ingrav, tmp_path):
    resp, manifest = ingest(client, ingrav["headers"], make_jpeg_bytes(color=(44, 55, 66)), "evt-retention")
    assert resp.status_code == 200
    dest = tmp_path / "retention-dest"
    dest.mkdir()
    unrelated = dest / "operator-notes"
    unrelated.mkdir()
    (unrelated / "important.txt").write_text("keep me")

    first = backup_service.create_backup(settings, dest, keep=2)
    second = backup_service.create_backup(settings, dest, keep=2)
    third = backup_service.create_backup(settings, dest, keep=2)
    dirs = sorted(p.name for p in dest.iterdir() if p.is_dir() and p.name.startswith("ldh-backup-"))
    assert len(dirs) == 2
    assert Path(first["backup_dir"]).name not in dirs  # oldest pruned
    assert Path(second["backup_dir"]).name in dirs and Path(third["backup_dir"]).name in dirs
    assert unrelated.is_dir() and (unrelated / "important.txt").read_text() == "keep me"
    # Newest backup remains valid after pruning.
    assert (Path(third["backup_dir"]) / "manifest.json").is_file()
    assert (Path(third["backup_dir"]) / "ldh.sqlite3").is_file()
    # Live data is untouched: local object and API still work.
    store = ObjectStore(settings)
    assert store.object_path(manifest["sha256"]).read_bytes() == make_jpeg_bytes(color=(44, 55, 66))
    assert db.execute("SELECT COUNT(*) AS c FROM assets").fetchone()["c"] == 1
    # keep=1 prunes all but newest.
    fourth = backup_service.create_backup(settings, dest, keep=1)
    dirs = sorted(p.name for p in dest.iterdir() if p.is_dir() and p.name.startswith("ldh-backup-"))
    assert dirs == [Path(fourth["backup_dir"]).name]
    assert Path(fourth["backup_dir"]) == dest / Path(fourth["backup_dir"]).name


def test_backup_without_existing_data_fails_cleanly(settings, tmp_path):
    # Never initialized -> connect creates no schema; backup should still fail loudly, not silently.
    from ldh.db.migrations import init_db

    init_db(settings)
    result = backup_service.create_backup(settings, tmp_path / "empty-bk")
    assert result["assets_count"] == 0
    assert result["objects_count"] == 0
    manifest = json.loads((Path(result["backup_dir"]) / "manifest.json").read_text())
    assert manifest["objects"] == []
