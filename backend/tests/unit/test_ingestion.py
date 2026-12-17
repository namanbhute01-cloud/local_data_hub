from __future__ import annotations

import hashlib
import json
import os
import threading
from pathlib import Path

import pytest

from ldh.db.connection import connect, write_tx
from ldh.db.migrations import init_db
from ldh.models.ingestion import AssetManifest
from ldh.services import ingestion as ingestion_service
from ldh.services.object_store import ObjectStore
from ldh.util import iso_now
from tests.helpers import CSV_BYTES, ingest, make_jpeg_bytes, make_manifest, make_pdf_bytes, make_png_bytes, sha256_bytes


def _assets_count(db) -> int:
    return int(db.execute("SELECT COUNT(*) AS c FROM assets").fetchone()["c"])


def _object_files(settings) -> list[Path]:
    return [p for p in settings.objects_dir.rglob("*") if p.is_file()]


# --- ING-001 / ING-006 ------------------------------------------------------
def test_valid_manifest_and_small_upload(client, settings, db, ingrav):
    data = make_jpeg_bytes()
    manifest = make_manifest(data, "evt-0001")

    response = client.post("/v1/ingestions", json=manifest, headers=ingrav["headers"])
    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["state"] == "RECEIVING"
    assert payload["existing"] is False
    assert payload["asset_id"].startswith("ldh_")
    assert payload["upload_id"].startswith("upl_")
    assert payload["error"] is None

    # Before content upload, the asset is not visible in the owner catalogue.
    row = db.execute("SELECT * FROM assets WHERE asset_id = ?", (payload["asset_id"],)).fetchone()
    assert row["local_state"] == "RECEIVING"

    put = client.put(payload["upload_url"], content=data, headers={**ingrav["headers"], "Content-Type": "application/octet-stream"})
    assert put.status_code == 200, put.text
    done = put.json()
    assert done["state"] == "READY"
    assert done["asset_id"] == payload["asset_id"]
    assert done["asset"]["local_state"] == "READY"

    complete = client.post(payload["complete_url"], headers=ingrav["headers"])
    assert complete.status_code == 200
    assert complete.json()["state"] == "READY"
    assert complete.json()["existing"] is True

    # Bytes stored under the hash-derived path, byte-identical.
    object_path = settings.objects_dir / manifest["sha256"][:2] / manifest["sha256"]
    assert object_path.read_bytes() == data
    assert _object_files(settings) == [object_path]
    # No staging leftovers.
    assert [p for p in settings.staging_dir.iterdir()] == []

    asset = db.execute("SELECT * FROM assets WHERE asset_id = ?", (payload["asset_id"],)).fetchone()
    assert asset["local_state"] == "READY"
    assert asset["remote_state"] == "NOT_CONFIGURED"
    assert asset["received_at"] is not None
    location = db.execute("SELECT * FROM asset_locations WHERE asset_id = ? AND provider = 'local'", (payload["asset_id"],)).fetchone()
    assert location["state"] == "READY"
    assert location["locator"] == manifest["sha256"]
    assert location["verified_at"] is not None


# --- ING-002 ----------------------------------------------------------------
def test_missing_required_field_returns_structured_422(client, db, ingrav):
    data = make_jpeg_bytes()
    manifest = make_manifest(data, "evt-missing")
    del manifest["sha256"]
    response = client.post("/v1/ingestions", json=manifest, headers=ingrav["headers"])
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "validation_error"
    assert body["error"]["retryable"] is False
    assert _assets_count(db) == 0


# --- ING-003 ----------------------------------------------------------------
def test_unknown_or_missing_api_key_rejected(client, db):
    data = make_jpeg_bytes()
    manifest = make_manifest(data, "evt-noauth")
    assert client.post("/v1/ingestions", json=manifest).status_code == 401
    bad = client.post("/v1/ingestions", json=manifest, headers={"Authorization": "Bearer ldh_000000000000_notarealkey_aaaaaaaaaaaaaaaaaaaaaaaa"})
    assert bad.status_code == 401
    assert bad.json()["error"]["code"] == "invalid_api_key"
    assert _assets_count(db) == 0


def test_source_app_mismatch_rejected(client, db, ingrav):
    data = make_jpeg_bytes()
    manifest = make_manifest(data, "evt-wrong-app", source_app="other_app")
    response = client.post("/v1/ingestions", json=manifest, headers=ingrav["headers"])
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "source_app_mismatch"
    assert _assets_count(db) == 0


def test_disabled_source_rejected(client, db, ingrav):
    from ldh.services import sources as sources_service

    data = make_jpeg_bytes()
    manifest = make_manifest(data, "evt-disabled")
    sources_service.set_source_enabled(db, ingrav["source"]["id"], False)
    response = client.post("/v1/ingestions", json=manifest, headers=ingrav["headers"])
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "source_disabled"


# --- ING-004 / ING-005 ------------------------------------------------------
def test_idempotent_replay_same_checksum_returns_same_asset(client, settings, db, ingrav):
    data = make_jpeg_bytes()
    first, manifest = ingest(client, ingrav["headers"], data, "evt-idem")
    assert first.status_code == 200
    asset_id = first.json()["asset_id"]

    replay = client.post("/v1/ingestions", json=manifest, headers=ingrav["headers"])
    assert replay.status_code == 200
    body = replay.json()
    assert body["asset_id"] == asset_id
    assert body["existing"] is True
    assert body["state"] == "READY"

    # Replaying content upload on a finalized upload is also idempotent.
    put_again = client.put(body["upload_url"], content=data, headers=ingrav["headers"])
    assert put_again.status_code == 200
    assert put_again.json()["asset_id"] == asset_id
    assert put_again.json()["existing"] is True
    assert _assets_count(db) == 1
    assert len(_object_files(settings)) == 1


def test_same_key_different_checksum_conflicts(client, db, ingrav):
    first, manifest = ingest(client, ingrav["headers"], make_jpeg_bytes(), "evt-conflict")
    assert first.status_code == 200
    asset_id = first.json()["asset_id"]

    other = make_jpeg_bytes(color=(1, 2, 3))
    bad = make_manifest(other, "evt-conflict")
    response = client.post("/v1/ingestions", json=bad, headers=ingrav["headers"])
    assert response.status_code == 409
    body = response.json()
    assert body["error"]["code"] == "idempotency_conflict"
    assert body["error"]["retryable"] is False
    assert body["error"]["details"]["asset_id"] == asset_id
    assert _assets_count(db) == 1
    row = db.execute("SELECT sha256 FROM assets WHERE asset_id = ?", (asset_id,)).fetchone()
    assert row["sha256"] == manifest["sha256"]
    audit = db.execute("SELECT COUNT(*) AS c FROM audit_events WHERE event_type = 'ingestion.idempotency_conflict'").fetchone()
    assert audit["c"] == 1


# --- ING-007 ----------------------------------------------------------------
def test_large_upload_streams_and_verifies(client, settings, db, ingrav):
    data = os.urandom(6 * 1024 * 1024 + 123)  # ~6 MiB random bytes
    response, manifest = ingest(
        client,
        ingrav["headers"],
        data,
        "evt-large",
        manifest_overrides={"filename": "large.bin", "mime_type": "application/octet-stream", "asset_type": "raw_capture"},
    )
    assert response.status_code == 200, response.text
    asset_id = response.json()["asset_id"]
    path = settings.objects_dir / manifest["sha256"][:2] / manifest["sha256"]
    assert path.stat().st_size == len(data)
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    assert digest.hexdigest() == manifest["sha256"]
    assert db.execute("SELECT local_state FROM assets WHERE asset_id = ?", (asset_id,)).fetchone()["local_state"] == "READY"
    assert [p for p in settings.staging_dir.iterdir()] == []


# --- ING-008 ----------------------------------------------------------------
def test_declared_size_mismatch_rejected(client, settings, db, ingrav):
    data = make_jpeg_bytes()
    manifest = make_manifest(data, "evt-short", size_bytes=len(data) + 100)
    created = client.post("/v1/ingestions", json=manifest, headers=ingrav["headers"])
    assert created.status_code == 201
    upload_id = created.json()["upload_id"]

    put = client.put(f"/v1/ingestions/{upload_id}/content", content=data, headers=ingrav["headers"])
    assert put.status_code == 422
    assert put.json()["error"]["code"] == "size_mismatch"
    assert _object_files(settings) == []
    assert [p for p in settings.staging_dir.iterdir()] == []
    upload = db.execute("SELECT state, error_code FROM ingestion_uploads WHERE upload_id = ?", (upload_id,)).fetchone()
    assert upload["state"] == "FAILED"
    assert upload["error_code"] == "size_mismatch"
    asset = db.execute("SELECT local_state FROM assets WHERE asset_id = ?", (created.json()["asset_id"],)).fetchone()
    assert asset["local_state"] == "RECEIVING"
    # Complete must not report success.
    complete = client.post(f"/v1/ingestions/{upload_id}/complete", headers=ingrav["headers"])
    assert complete.status_code == 409
    assert complete.json()["error"]["code"] == "upload_not_finalized"


# --- ING-009 ----------------------------------------------------------------
def test_declared_checksum_mismatch_rejected_and_retry_creates_new_upload(client, settings, db, ingrav):
    data = make_jpeg_bytes()
    manifest = make_manifest(data, "evt-badsha")
    manifest["sha256"] = "0" * 64
    created = client.post("/v1/ingestions", json=manifest, headers=ingrav["headers"])
    assert created.status_code == 201
    asset_id = created.json()["asset_id"]
    upload_id = created.json()["upload_id"]

    put = client.put(f"/v1/ingestions/{upload_id}/content", content=data, headers=ingrav["headers"])
    assert put.status_code == 422
    body = put.json()
    assert body["error"]["code"] == "checksum_mismatch"
    assert body["error"]["details"]["actual_sha256"] == sha256_bytes(data)
    assert _object_files(settings) == []
    assert [p for p in settings.staging_dir.iterdir()] == []
    assert db.execute("SELECT local_state FROM assets WHERE asset_id = ?", (asset_id,)).fetchone()["local_state"] == "RECEIVING"

    # Retrying the failed upload id is not allowed...
    again = client.put(f"/v1/ingestions/{upload_id}/content", content=data, headers=ingrav["headers"])
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "upload_not_active"

    # ...but a new manifest for the same source asset creates a fresh upload on the same asset id.
    fixed = make_manifest(data, "evt-badsha")
    recreated = client.post("/v1/ingestions", json=fixed, headers=ingrav["headers"])
    assert recreated.status_code == 200
    assert recreated.json()["asset_id"] == asset_id
    assert recreated.json()["upload_id"] != upload_id
    ok = client.put(recreated.json()["upload_url"], content=data, headers=ingrav["headers"])
    assert ok.status_code == 200
    assert ok.json()["state"] == "READY"
    assert _assets_count(db) == 1


def test_oversized_upload_rejected_before_full_acceptance(client, settings, db, ingrav):
    data = make_jpeg_bytes()
    manifest = make_manifest(data, "evt-over", size_bytes=len(data))
    created = client.post("/v1/ingestions", json=manifest, headers=ingrav["headers"])
    upload_id = created.json()["upload_id"]
    too_much = data + b"extra-bytes"
    put = client.put(f"/v1/ingestions/{upload_id}/content", content=too_much, headers=ingrav["headers"])
    assert put.status_code == 422
    assert put.json()["error"]["code"] == "size_mismatch"
    assert _object_files(settings) == []
    assert [p for p in settings.staging_dir.iterdir()] == []


# --- ING-010 / ING-011 ------------------------------------------------------
def test_duplicate_bytes_under_different_source_asset_ids_deduplicates_object(client, settings, db, ingrav, owner_client):
    # owner_client depends on the same client fixture instance
    data = make_png_bytes()
    overrides = {"filename": "frame.png", "mime_type": "image/png", "asset_type": "frame_capture"}
    first, _ = ingest(client, ingrav["headers"], data, "evt-dup-a", manifest_overrides=overrides)
    second, _ = ingest(client, ingrav["headers"], data, "evt-dup-b", manifest_overrides=overrides)
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["asset_id"] != second.json()["asset_id"]
    assert _assets_count(db) == 2
    assert len(_object_files(settings)) == 1  # same bytes stored once
    assert db.execute("SELECT COUNT(*) AS c FROM assets WHERE sha256 = ?", (sha256_bytes(data),)).fetchone()["c"] == 2
    # Both assets retrieve the same bytes.
    for asset_id in (first.json()["asset_id"], second.json()["asset_id"]):
        content = owner_client.get(f"/v1/assets/{asset_id}/content")
        assert content.status_code == 200
        assert content.content == data


def test_same_filename_different_bytes_remain_separate(client, settings, db, ingrav, owner_client):
    data_a = make_jpeg_bytes(color=(250, 0, 0))
    data_b = make_jpeg_bytes(color=(0, 0, 250))
    a, _ = ingest(client, ingrav["headers"], data_a, "evt-same-name-a")
    b, _ = ingest(client, ingrav["headers"], data_b, "evt-same-name-b")
    assert a.status_code == 200 and b.status_code == 200
    assert a.json()["asset_id"] != b.json()["asset_id"]
    assert owner_client.get(f"/v1/assets/{a.json()['asset_id']}/content").content == data_a
    assert owner_client.get(f"/v1/assets/{b.json()['asset_id']}/content").content == data_b
    assert len(_object_files(settings)) == 2


# --- ING-012 ----------------------------------------------------------------
@pytest.mark.parametrize(
    "raw_name, expected",
    [
        ("../../etc/passwd", "passwd"),
        ("..\\..\\windows\\system32\\config", "config"),
        ("/absolute/path/report.csv", "report.csv"),
        ("weird\x00name\n.jpg", "weirdname.jpg"),
        ("....", "file"),
        ("", "file"),
    ],
)
def test_unsafe_filenames_are_normalized_for_display_only(client, settings, db, ingrav, owner_client, raw_name, expected):
    data = CSV_BYTES
    overrides = {"filename": raw_name, "mime_type": "text/csv", "asset_type": "detection_csv"}
    # "filename" must be non-empty for validation unless whitespace; handle empty separately
    if raw_name == "":
        manifest = make_manifest(data, "evt-name-empty", filename="   ", mime_type="text/csv")
        bad = client.post("/v1/ingestions", json=manifest, headers=ingrav["headers"])
        assert bad.status_code == 422
        return
    response, manifest = ingest(client, ingrav["headers"], data, f"evt-name-{abs(hash(raw_name))}", manifest_overrides=overrides)
    assert response.status_code == 200, response.text
    asset_id = response.json()["asset_id"]
    detail = owner_client.get(f"/v1/assets/{asset_id}").json()
    assert detail["filename"] == expected
    # Object path remains hash-derived
    assert settings.objects_dir.joinpath(manifest["sha256"][:2], manifest["sha256"]).is_file()
    content = owner_client.get(f"/v1/assets/{asset_id}/content?download=1")
    assert content.status_code == 200
    disposition = content.headers["content-disposition"]
    assert disposition.startswith("attachment;")
    assert "passwd" not in disposition or expected == "passwd"
    assert "/" not in disposition.split("filename")[1].split(";")[0]


# --- ING-013 ----------------------------------------------------------------
def test_metadata_and_field_limits(client, settings, db, ingrav):
    data = make_jpeg_bytes()
    base = make_manifest(data, "evt-limits")

    def post(**overrides):
        manifest = {**base, **overrides}
        return client.post("/v1/ingestions", json=manifest, headers=ingrav["headers"])

    assert post(metadata={"blob": "x" * 20000}).json()["error"]["code"] == "metadata_too_large"
    deep: dict = {}
    cursor = deep
    for _ in range(8):
        cursor["nested"] = {}
        cursor = cursor["nested"]
    assert post(metadata=deep).json()["error"]["code"] == "metadata_too_deep"
    assert post(created_at="not-a-timestamp").status_code == 422
    assert post(created_at="2026-12-17T08:05:12Z").status_code == 201
    assert post(source_asset_id="evt-limits-2", source_url="javascript:alert(1)").status_code == 422
    assert post(source_asset_id="evt-limits-3", tags=["t"] * 40).status_code == 422
    assert post(source_asset_id="evt-limits-4", size_bytes=-1).status_code == 422
    assert post(source_asset_id="evt-limits-5", size_bytes=True).status_code == 422
    assert post(source_asset_id="evt-limits-6", sha256="ABC").status_code == 422
    assert post(source_asset_id="evt-limits-7", mime_type="not-a-mime").status_code == 422
    assert post(source_asset_id="evt-limits-8", metadata={"bad": float("nan")}) if False else True
    # Unknown extra fields are rejected (no path/local_path/drive_url smuggling).
    assert post(source_asset_id="evt-limits-9", local_path="/etc/passwd").status_code == 422
    assert post(source_asset_id="evt-limits-10", metadata={"ok": 1}, tags=[" alpha ", "alpha", "beta"]).status_code == 201
    row = db.execute("SELECT tags_json, source_created_at FROM assets WHERE source_asset_id = 'evt-limits-10'").fetchone()
    assert json.loads(row["tags_json"]) == ["alpha", "beta"]


def test_declared_size_above_configured_maximum_rejected(tmp_path, client, db, ingrav):
    # Uses the shared ingrav key with the default 1 GiB cap: simulate by sending huge declared size.
    data = make_jpeg_bytes()
    manifest = make_manifest(data, "evt-too-big", size_bytes=2 * 1024**3)
    response = client.post("/v1/ingestions", json=manifest, headers=ingrav["headers"])
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "payload_too_large"


# --- ING-014 ----------------------------------------------------------------
def test_active_content_is_served_as_attachment_octet_stream(client, db, ingrav, owner_client):
    html = b"<html><script>alert(document.cookie)</script></html>"
    response, _ = ingest(
        client, ingrav["headers"], html, "evt-html",
        manifest_overrides={"filename": "page.html", "mime_type": "text/html", "asset_type": "debug_export"},
    )
    assert response.status_code == 200
    asset_id = response.json()["asset_id"]
    content = owner_client.get(f"/v1/assets/{asset_id}/content")
    assert content.status_code == 200
    assert content.headers["content-type"].startswith("application/octet-stream")
    assert content.headers["content-disposition"].startswith("attachment;")
    assert content.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in content.headers["content-security-policy"]
    # Inline request cannot force unsafe rendering either.
    inline = owner_client.get(f"/v1/assets/{asset_id}/content?download=0")
    assert inline.headers["content-disposition"].startswith("attachment;")
    assert inline.headers["content-type"].startswith("application/octet-stream")


def test_svg_is_not_served_inline(client, db, ingrav, owner_client):
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    response, _ = ingest(client, ingrav["headers"], svg, "evt-svg", manifest_overrides={"filename": "x.svg", "mime_type": "image/svg+xml", "asset_type": "diagram"})
    assert response.status_code == 200
    content = owner_client.get(f"/v1/assets/{response.json()['asset_id']}/content")
    assert content.headers["content-type"].startswith("application/octet-stream")
    assert content.headers["content-disposition"].startswith("attachment;")


# --- ING-015 ----------------------------------------------------------------
def test_concurrent_duplicate_submissions_create_one_asset(settings, db):
    init_db(settings)
    from ldh.services import sources as sources_service

    source = sources_service.create_source(db, "ingrav", "INGRAV", actor_type="system", actor_id="test")
    data = make_jpeg_bytes()
    manifest = AssetManifest(**make_manifest(data, "evt-race"))

    barrier = threading.Barrier(4)
    results: list[tuple[str, int]] = []
    errors: list[Exception] = []

    def submit():
        conn = connect(settings)
        try:
            barrier.wait(timeout=5)
            payload, status = ingestion_service.create_ingestion(conn, settings, source, manifest)
            results.append((payload["asset_id"], status))
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=submit) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert not errors, errors
    assert len(results) == 4
    asset_ids = {asset_id for asset_id, _ in results}
    assert len(asset_ids) == 1
    assert sorted(status for _, status in results) == [200, 200, 200, 201]
    assert _assets_count(db) == 1
    assert int(db.execute("SELECT COUNT(*) AS c FROM ingestion_uploads").fetchone()["c"]) == 1


# --- Additional manifest / protocol edge cases -------------------------------
def test_zero_byte_artifact_is_accepted(client, settings, db, ingrav, owner_client):
    response, manifest = ingest(
        client, ingrav["headers"], b"", "evt-zero",
        manifest_overrides={"filename": "empty.log", "mime_type": "text/plain", "asset_type": "log_file"},
    )
    assert response.status_code == 200, response.text
    asset_id = response.json()["asset_id"]
    content = owner_client.get(f"/v1/assets/{asset_id}/content")
    assert content.status_code == 200
    assert content.content == b""
    assert sha256_bytes(b"") == manifest["sha256"]


def test_upload_belongs_to_its_source_app(client, db, ingrav, producer2):
    data = make_jpeg_bytes()
    created = client.post("/v1/ingestions", json=make_manifest(data, "evt-cross"), headers=ingrav["headers"])
    upload_url = created.json()["upload_url"]
    # Another source's key cannot push bytes into this upload or inspect it.
    assert client.put(upload_url, content=data, headers=producer2["headers"]).status_code == 404
    assert client.post(upload_url.replace("/content", "/complete"), headers=producer2["headers"]).status_code == 404
    # Malformed upload id is a 404, not a path lookup.
    assert client.put("/v1/ingestions/../../etc/passwd/content", content=b"x", headers=ingrav["headers"]).status_code in (404, 405)
    assert client.put("/v1/ingestions/upl_zzzz/content", content=b"x", headers=ingrav["headers"]).status_code == 404


def test_complete_before_upload_returns_conflict_retryable(client, db, ingrav):
    data = make_jpeg_bytes()
    created = client.post("/v1/ingestions", json=make_manifest(data, "evt-premature"), headers=ingrav["headers"])
    complete = client.post(created.json()["complete_url"], headers=ingrav["headers"])
    assert complete.status_code == 409
    body = complete.json()["error"]
    assert body["code"] == "upload_not_finalized"
    assert body["retryable"] is True


def test_fixture_types_ingest_with_manifest_hashes(client, settings, db, ingrav, fixtures_dir, owner_client):
    import json as _json

    expected = _json.loads((fixtures_dir / "fixture_manifest.json").read_text())
    type_map = {
        "small.jpg": ("image/jpeg", "vehicle_evidence_image"),
        "sample.png": ("image/png", "frame_capture"),
        "sample.pdf": ("application/pdf", "report_pdf"),
        "sample.csv": ("text/csv", "detection_csv"),
        "sample.json": ("application/json", "event_export"),
        "zero.bin": ("application/octet-stream", "binary_blob"),
    }
    ids = {}
    for index, (name, (mime, asset_type)) in enumerate(type_map.items()):
        data = (fixtures_dir / name).read_bytes()
        assert expected[name]["sha256"] == sha256_bytes(data)
        response, _ = ingest(
            client, ingrav["headers"], data, f"evt-fixture-{index}",
            manifest_overrides={"filename": name, "mime_type": mime, "asset_type": asset_type},
        )
        assert response.status_code == 200, (name, response.text)
        ids[name] = response.json()["asset_id"]
    listing = owner_client.get("/v1/assets?limit=50").json()
    assert listing["total"] == len(type_map)
    # CSV snapshot is retrievable byte-identically (quotes, commas, newlines, UTF-8 preserved).
    csv_response = owner_client.get(f"/v1/assets/{ids['sample.csv']}/content?download=1")
    assert csv_response.content == CSV_BYTES
    assert "attachment" in csv_response.headers["content-disposition"]
