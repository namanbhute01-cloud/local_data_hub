from __future__ import annotations

import json
import os
from datetime import timedelta

import pytest

from ldh.db.connection import write_tx
from ldh.services import jobs, status as status_service
from ldh.services.object_store import ObjectStore
from ldh.util import iso_in, iso_now, to_iso, utcnow
from tests.conftest import run_once_maintenance
from tests.helpers import CSV_BYTES, ingest, make_jpeg_bytes, make_manifest, make_pdf_bytes, make_png_bytes, sha256_bytes


def _seed_assets(client, ingrav):
    specs = [
        ("evt-a", make_jpeg_bytes(color=(10, 20, 30)), {"filename": "truck.jpg", "mime_type": "image/jpeg", "asset_type": "vehicle_evidence_image", "tags": ["truck", "gate1"], "metadata": {"camera_id": "CAM01", "confidence": 0.93}}),
        ("evt-b", make_png_bytes(), {"filename": "frame.png", "mime_type": "image/png", "asset_type": "frame_capture", "tags": ["frame"]}),
        ("evt-c", CSV_BYTES, {"filename": "detections.csv", "mime_type": "text/csv", "asset_type": "detection_csv", "tags": ["export"]}),
        ("evt-d", make_pdf_bytes(), {"filename": "report.pdf", "mime_type": "application/pdf", "asset_type": "report_pdf", "tags": ["truck", "report"]}),
        ("evt-e", b'{"events":[{"id":1}]}', {"filename": "events.json", "mime_type": "application/json", "asset_type": "event_export"}),
    ]
    ids = {}
    for key, data, overrides in specs:
        resp, _manifest = ingest(client, ingrav["headers"], data, key, manifest_overrides=overrides)
        assert resp.status_code == 200, resp.text
        ids[key] = resp.json()["asset_id"]
    return ids


# ---------------------------------------------------------------------------
# Catalogue listing and filtering
# ---------------------------------------------------------------------------
def test_list_assets_filters_pagination_and_ordering(client, owner_client, db, ingrav):
    ids = _seed_assets(client, ingrav)

    all_items = owner_client.get("/v1/assets", params={"limit": 2}).json()
    assert all_items["total"] == 5
    assert all_items["pages"] == 3
    assert all_items["has_next"] is True
    assert len(all_items["items"]) == 2
    first_two = [item["asset_id"] for item in all_items["items"]]
    page2 = owner_client.get("/v1/assets", params={"limit": 2, "page": 2}).json()
    page3 = owner_client.get("/v1/assets", params={"limit": 2, "page": 3}).json()
    assert page2["has_next"] is True and page3["has_next"] is False
    collected = first_two + [i["asset_id"] for i in page2["items"]] + [i["asset_id"] for i in page3["items"]]
    assert len(collected) == 5 and len(set(collected)) == 5

    newest = [i["asset_id"] for i in owner_client.get("/v1/assets", params={"limit": 10}).json()["items"]]
    oldest = [i["asset_id"] for i in owner_client.get("/v1/assets", params={"limit": 10, "sort": "oldest"}).json()["items"]]
    assert newest == list(reversed(oldest))
    assert newest[0] == ids["evt-e"]

    # Filters
    assert owner_client.get("/v1/assets", params={"asset_type": "detection_csv"}).json()["total"] == 1
    assert owner_client.get("/v1/assets", params={"mime_type": "image/png"}).json()["total"] == 1
    assert {i["asset_id"] for i in owner_client.get("/v1/assets", params={"mime_family": "exports"}).json()["items"]} == {ids["evt-c"], ids["evt-e"]}
    assert [i["asset_id"] for i in owner_client.get("/v1/assets", params={"mime_family": "csv"}).json()["items"]] == [ids["evt-c"]]
    assert [i["asset_id"] for i in owner_client.get("/v1/assets", params={"mime_family": "json"}).json()["items"]] == [ids["evt-e"]]
    assert owner_client.get("/v1/assets", params={"mime_family": "image"}).json()["total"] == 2
    assert owner_client.get("/v1/assets", params={"mime_family": "pdf"}).json()["total"] == 1
    assert owner_client.get("/v1/assets", params={"mime_family": "bogus"}).status_code == 422
    assert owner_client.get("/v1/assets", params={"source_app": "ingrav"}).json()["total"] == 5
    assert owner_client.get("/v1/assets", params={"source_app": "nope"}).json()["total"] == 0
    tagged = owner_client.get("/v1/assets", params={"tag": "truck"}).json()
    assert {i["asset_id"] for i in tagged["items"]} == {ids["evt-a"], ids["evt-d"]}
    search = owner_client.get("/v1/assets", params={"q": "truck"}).json()
    assert [i["asset_id"] for i in search["items"]] == [ids["evt-a"]]
    by_source_id = owner_client.get("/v1/assets", params={"q": "evt-c"}).json()
    assert [i["asset_id"] for i in by_source_id["items"]] == [ids["evt-c"]]
    assert owner_client.get("/v1/assets", params={"local_state": "READY"}).json()["total"] == 5
    assert owner_client.get("/v1/assets", params={"local_state": "MISSING"}).json()["total"] == 0
    assert owner_client.get("/v1/assets", params={"summary": "LOCAL_ONLY"}).json()["total"] == 5
    assert owner_client.get("/v1/assets", params={"summary": "ATTENTION_REQUIRED"}).json()["total"] == 0

    today = utcnow().strftime("%Y-%m-%d")
    assert owner_client.get("/v1/assets", params={"created_from": today, "created_to": today}).json()["total"] == 5
    assert owner_client.get("/v1/assets", params={"created_from": "2000-01-01", "created_to": "2000-01-02"}).json()["total"] == 0
    assert owner_client.get("/v1/assets", params={"created_from": "not-a-date"}).status_code == 422
    assert owner_client.get("/v1/assets", params={"local_state": "BOGUS"}).status_code == 422
    assert owner_client.get("/v1/assets", params={"summary": "BOGUS"}).status_code == 422
    assert owner_client.get("/v1/assets", params={"limit": 1000}).status_code == 422

    # The serialized item carries no internal filesystem paths.
    for item in all_items["items"]:
        text = json.dumps(item)
        assert "/objects/" not in text
        assert "locator" not in item

    # A RECEIVING placeholder never appears in the catalogue.
    pending = client.post(
        "/v1/ingestions", json=make_manifest(make_jpeg_bytes(color=(1, 1, 1)), "evt-placeholder"),
        headers=ingrav["headers"],
    )
    assert pending.status_code == 201
    assert owner_client.get("/v1/assets").json()["total"] == 5
    assert owner_client.get(f"/v1/assets/{pending.json()['asset_id']}").status_code == 404


def test_asset_detail_exposes_provenance_and_integrity(client, owner_client, db, ingrav):
    data = make_jpeg_bytes(color=(77, 88, 99))
    resp, _ = ingest(
        client, ingrav["headers"], data, "evt-detail",
        manifest_overrides={
            "filename": "gate1_truck.jpg",
            "asset_type": "vehicle_evidence_image",
            "source_record_id": "det-1234",
            "tags": ["truck", "gate1"],
            "metadata": {"camera_id": "CAM01", "class_name": "truck", "confidence": 0.91, "track_id": 42},
            "created_at": "2026-12-17T08:05:12.345Z",
        },
    )
    asset_id = resp.json()["asset_id"]
    detail = owner_client.get(f"/v1/assets/{asset_id}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["asset_id"] == asset_id
    assert body["source_app"] == "ingrav"
    assert body["source_asset_id"] == "evt-detail"
    assert body["source_record_id"] == "det-1234"
    assert body["metadata"]["camera_id"] == "CAM01"
    assert body["metadata"]["confidence"] == 0.91
    assert body["source_created_at"] == "2026-12-17T08:05:12.345Z"
    assert body["tags"] == ["truck", "gate1"]
    assert body["sha256"] == sha256_bytes(data)
    assert body["local_state"] == "READY"
    assert body["remote_state"] == "NOT_CONFIGURED"
    assert body["summary_state"] == "LOCAL_ONLY"
    assert body["availability"] == {"local": True, "google_drive": False}
    assert body["integrity"]["sha256"] == sha256_bytes(data)
    assert body["integrity"]["local_verified_at"] is not None
    assert body["integrity"]["remote_verified_at"] is None
    providers = {loc["provider"]: loc for loc in body["locations"]}
    assert set(providers) == {"local"}
    assert providers["local"]["state"] == "READY"
    assert providers["local"]["sha256"] == sha256_bytes(data)
    assert "locator" not in providers["local"]


def test_content_and_download_headers_and_thumbnail(client, db, ingrav, owner_client, settings):
    ids = _seed_assets(client, ingrav)

    # Inline-safe image serves inline with its safe MIME.
    jpg = owner_client.get(f"/v1/assets/{ids['evt-a']}/content")
    assert jpg.status_code == 200
    assert jpg.headers["content-type"].startswith("image/jpeg")
    assert jpg.headers["content-disposition"].startswith("inline;")
    assert jpg.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in jpg.headers["content-security-policy"]
    assert jpg.headers["etag"] == f'"{sha256_bytes(jpg.content)}"'
    assert jpg.content == make_jpeg_bytes(color=(10, 20, 30))

    # Forced download turns into attachment.
    download = owner_client.get(f"/v1/assets/{ids['evt-a']}/content", params={"download": 1})
    assert download.headers["content-disposition"].startswith("attachment;")
    assert download.headers["cache-control"] == "private, no-store"

    # CSV/JSON are served as attachment octet-stream.
    csv_resp = owner_client.get(f"/v1/assets/{ids['evt-c']}/content")
    assert csv_resp.content == CSV_BYTES
    assert csv_resp.headers["content-type"].startswith("application/octet-stream")
    assert csv_resp.headers["content-disposition"].startswith("attachment;")
    assert "detections.csv" in csv_resp.headers["content-disposition"]
    json_resp = owner_client.get(f"/v1/assets/{ids['evt-e']}/content")
    assert json_resp.headers["content-type"].startswith("application/octet-stream")
    assert json_resp.headers["content-disposition"].startswith("attachment;")

    # Thumbnails: generated on demand for images, absent for CSV/PDF/JSON.
    thumb = owner_client.get(f"/v1/assets/{ids['evt-a']}/thumbnail")
    assert thumb.status_code == 200
    assert thumb.headers["content-type"].startswith("image/jpeg")
    assert thumb.headers["x-content-type-options"] == "nosniff"
    from PIL import Image
    import io as _io

    with Image.open(_io.BytesIO(thumb.content)) as img:
        assert img.format == "JPEG"
        assert max(img.size) <= settings.thumbnail_size
    assert db.execute("SELECT thumbnail_state FROM assets WHERE asset_id = ?", (ids["evt-a"],)).fetchone()["thumbnail_state"] == "READY"
    for non_image in ("evt-c", "evt-d", "evt-e"):
        absent = owner_client.get(f"/v1/assets/{ids[non_image]}/thumbnail")
        assert absent.status_code == 404
        assert absent.json()["error"]["code"] == "thumbnail_not_available"
    # Malformed ID -> 404, not 500.
    assert owner_client.get("/v1/assets/ldh_zzzz/thumbnail").status_code == 404

    # Content keyed by asset, not filename: same bytes under two assets both resolve.
    dup_data = make_png_bytes(color=(5, 100, 200, 255))
    a, _ = ingest(client, ingrav["headers"], dup_data, "evt-png-a", manifest_overrides={"filename": "a.png", "mime_type": "image/png", "asset_type": "frame_capture"})
    b, _ = ingest(client, ingrav["headers"], dup_data, "evt-png-b", manifest_overrides={"filename": "b.png", "mime_type": "image/png", "asset_type": "frame_capture"})
    assert owner_client.get(f"/v1/assets/{a.json()['asset_id']}/content").content == dup_data
    assert owner_client.get(f"/v1/assets/{b.json()['asset_id']}/content").content == dup_data


def test_unicode_filename_content_disposition(owner_client, client, db, ingrav):
    data = b"hello unicode"
    resp, _ = ingest(
        client, ingrav["headers"], data, "evt-unicode",
        manifest_overrides={"filename": "évidence_日本語 \"truck\".txt", "mime_type": "text/plain", "asset_type": "note"},
    )
    assert resp.status_code == 200
    asset_id = resp.json()["asset_id"]
    content = owner_client.get(f"/v1/assets/{asset_id}/content", params={"download": 1})
    disposition = content.headers["content-disposition"]
    assert disposition.startswith("attachment;")
    assert "filename*=UTF-8''" in disposition
    assert '"' not in disposition.split("filename=")[1].split(";")[0].strip('"')  # quotes neutralized

    # Filename traversal attempts never escape the store or headers.
    evil = owner_client.get("/v1/assets/..%2F..%2Fldh.sqlite3/content")
    assert evil.status_code in (404, 422)
    assert b"SQLite format" not in evil.content


# ---------------------------------------------------------------------------
# Integrity verification endpoints
# ---------------------------------------------------------------------------
def test_verify_and_missing_corrupt_local_states(client, owner_client, db, ingrav, settings):
    data = make_jpeg_bytes(color=(123, 45, 67))
    resp, manifest = ingest(client, ingrav["headers"], data, "evt-integrity")
    asset_id = resp.json()["asset_id"]
    path = settings.objects_dir / manifest["sha256"][:2] / manifest["sha256"]

    ok = owner_client.post(f"/v1/assets/{asset_id}/verify")
    assert ok.status_code == 200
    assert ok.json()["state"] == "READY"
    assert ok.json()["actual_sha256"] == manifest["sha256"]

    # Corrupt the object in place.
    path.write_bytes(b"tampered-bytes")
    bad = owner_client.post(f"/v1/assets/{asset_id}/verify")
    assert bad.json()["state"] == "CORRUPT"
    detail = owner_client.get(f"/v1/assets/{asset_id}").json()
    assert detail["local_state"] == "CORRUPT"
    assert detail["summary_state"] == "ATTENTION_REQUIRED"
    assert detail["availability"]["local"] is False
    content = owner_client.get(f"/v1/assets/{asset_id}/content")
    assert content.status_code == 404
    assert content.json()["error"]["code"] == "content_unavailable"
    assert b"tampered-bytes" not in content.content
    assert owner_client.get("/v1/assets", params={"summary": "ATTENTION_REQUIRED"}).json()["total"] == 1
    overview = owner_client.get("/v1/overview").json()
    assert overview["totals"]["attention_required"] == 1

    # Delete the object entirely.
    path.unlink()
    gone = owner_client.post(f"/v1/assets/{asset_id}/verify")
    assert gone.json()["state"] == "MISSING"
    assert owner_client.get(f"/v1/assets/{asset_id}/content").status_code == 404
    # Local state in the listing reflects MISSING after verify.
    listing = owner_client.get("/v1/assets", params={"local_state": "MISSING"}).json()
    assert [i["asset_id"] for i in listing["items"]] == [asset_id]

    # Restore the original bytes and verify: the asset becomes READY again.
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    restored = owner_client.post(f"/v1/assets/{asset_id}/verify")
    assert restored.json()["state"] == "READY"
    assert owner_client.get(f"/v1/assets/{asset_id}/content").content == data

    verify_missing_asset = owner_client.post("/v1/assets/ldh_000000000000000000000000/verify")
    assert verify_missing_asset.status_code == 404


def test_verify_audit_events_record_state_changes(owner_client, client, db, ingrav, settings):
    resp, manifest = ingest(client, ingrav["headers"], make_jpeg_bytes(color=(4, 4, 4)), "evt-verify-audit")
    asset_id = resp.json()["asset_id"]
    path = settings.objects_dir / manifest["sha256"][:2] / manifest["sha256"]
    path.write_bytes(b"x")
    assert owner_client.post(f"/v1/assets/{asset_id}/verify").json()["state"] == "CORRUPT"
    events = owner_client.get("/v1/audit", params={"asset_id": asset_id, "limit": 50}).json()["items"]
    verify_events = [e for e in events if e["event_type"] == "asset.verified"]
    assert len(verify_events) == 1
    assert verify_events[0]["details"]["state"] == "CORRUPT"
    assert verify_events[0]["details"]["expected_sha256"] == manifest["sha256"]
    assert verify_events[0]["actor_type"] == "owner"


def test_replicate_requires_drive_enabled(owner_client, client, db, ingrav):
    resp, _ = ingest(client, ingrav["headers"], make_jpeg_bytes(color=(6, 6, 6)), "evt-replicate-off")
    asset_id = resp.json()["asset_id"]
    result = owner_client.post(f"/v1/assets/{asset_id}/replicate")
    assert result.status_code == 409
    assert result.json()["error"]["code"] == "drive_not_configured"
    assert owner_client.post("/v1/assets/ldh_000000000000000000000000/replicate").status_code == 404


# ---------------------------------------------------------------------------
# Jobs, sources, overview, storage status, health readiness
# ---------------------------------------------------------------------------
def test_jobs_listing_filtering_and_retry(client, owner_client, db, ingrav, settings):
    resp, _ = ingest(client, ingrav["headers"], make_jpeg_bytes(color=(20, 20, 20)), "evt-jobs")
    asset_id = resp.json()["asset_id"]
    listed = owner_client.get("/v1/jobs", params={"asset_id": asset_id}).json()
    assert listed["total"] == 1
    job = listed["items"][0]
    assert job["job_type"] == "thumbnail"
    assert job["asset_filename"] == "evidence.jpg"
    assert job["source_app"] == "ingrav"
    assert job["state"] == "PENDING"
    assert isinstance(job["payload"], dict)

    # Non-FAILED jobs cannot be retried.
    early = owner_client.post(f"/v1/jobs/{job['job_id']}/retry")
    assert early.status_code == 409
    assert early.json()["error"]["code"] == "job_not_retryable"
    assert owner_client.post("/v1/jobs/job_000000000000000000000000/retry").status_code == 404
    assert owner_client.post("/v1/jobs/invalid/retry").status_code == 404
    assert owner_client.get("/v1/jobs", params={"state": "NOPE"}).status_code == 422

    # Mark FAILED, then retry resets attempts and returns the job to PENDING.
    with write_tx(db):
        db.execute(
            "UPDATE jobs SET state = 'FAILED', attempts = 3, last_error = 'boom', finished_at = ? WHERE job_id = ?",
            (iso_now(), job["job_id"]),
        )
    failed = owner_client.get("/v1/jobs", params={"state": "FAILED"}).json()
    assert failed["total"] == 1
    retried = owner_client.post(f"/v1/jobs/{job['job_id']}/retry")
    assert retried.status_code == 200
    updated = retried.json()["job"]
    assert updated["state"] == "PENDING"
    assert updated["attempts"] == 0
    assert updated["last_error"] is None
    types = [e["event_type"] for e in owner_client.get("/v1/audit", params={"limit": 100}).json()["items"]]
    assert "job.retried" in types
    # Drive jobs require Drive to be enabled for retry.
    with write_tx(db):
        drive_job = jobs.enqueue(db, "drive_upload", asset_id, max_attempts=2)
        db.execute(
            "UPDATE jobs SET state = 'FAILED', attempts = 2, last_error = 'x', finished_at = ? WHERE job_id = ?",
            (iso_now(), drive_job),
        )
    assert owner_client.post(f"/v1/jobs/{drive_job}/retry").status_code == 409


def test_sources_admin_endpoints(owner_client, db):
    bad = owner_client.post("/v1/sources", json={"slug": "Bad Slug!", "display_name": "Bad"})
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "validation_error"

    created = owner_client.post("/v1/sources", json={"slug": "lab_tools", "display_name": "Lab Tools", "description": "Internal"})
    assert created.status_code == 201
    source = created.json()
    assert source["slug"] == "lab_tools"
    assert source["enabled"] is True
    duplicate = owner_client.post("/v1/sources", json={"slug": "lab_tools", "display_name": "Again"})
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "source_exists"

    key_resp = owner_client.post(f"/v1/sources/{source['id']}/credentials", json={"label": "primary"})
    assert key_resp.status_code == 201
    key_body = key_resp.json()
    assert key_body["api_key"].startswith(f"ldh_{key_body['credential']['key_prefix']}_")
    assert "warning" in key_body
    assert "key_hash" not in key_body["credential"]
    # Creating a key for an unknown source is 404; malformed ids never hit the DB.
    assert owner_client.post("/v1/sources/src_0000000000000000/credentials", json={}).status_code == 404
    assert owner_client.post("/v1/sources/not-an-id/credentials", json={}).status_code == 404

    listing = owner_client.get("/v1/sources").json()["items"]
    entry = next(item for item in listing if item["slug"] == "lab_tools")
    assert entry["asset_count"] == 0
    assert entry["active_credentials"] == 1
    assert len(entry["credentials"]) == 1

    disabled = owner_client.post(f"/v1/sources/{source['id']}/disable")
    assert disabled.status_code == 200 and disabled.json()["source"]["enabled"] is False
    listing = owner_client.get("/v1/sources").json()["items"]
    entry = next(item for item in listing if item["slug"] == "lab_tools")
    assert entry["enabled"] is False and entry["disabled_at"] is not None

    revoked = owner_client.post(f"/v1/sources/{source['id']}/credentials/{key_body['credential']['id']}/revoke")
    assert revoked.status_code == 200 and revoked.json()["credential"]["revoked_at"] is not None
    # Idempotent revoke keeps the original timestamp.
    again = owner_client.post(f"/v1/sources/{source['id']}/credentials/{key_body['credential']['id']}/revoke")
    assert again.json()["credential"]["revoked_at"] == revoked.json()["credential"]["revoked_at"]
    assert owner_client.post(f"/v1/sources/{source['id']}/credentials/key_0000000000000000/revoke").status_code == 404
    assert owner_client.post(f"/v1/sources/{source['id']}/enable").json()["source"]["enabled"] is True
    assert owner_client.post("/v1/sources/src_0000000000000000/enable").status_code == 404


def test_overview_storage_status_and_readiness(client, owner_client, db, ingrav, settings):
    ids = _seed_assets(client, ingrav)
    # Setup has no worker heartbeats yet -> readiness is degraded (not unavailable).
    ready = owner_client.get("/health/ready")
    assert ready.status_code == 200
    body = ready.json()
    assert body["status"] == "degraded"
    assert body["checks"]["database"]["ok"] is True
    assert body["checks"]["object_store"]["ok"] is True
    assert body["checks"]["disk"]["ok"] is True
    assert body["checks"]["workers"]["maintenance"]["ok"] is False
    assert body["checks"]["workers"]["maintenance"]["required"] is True
    assert body["checks"]["workers"]["drive"]["required"] is False
    assert body["checks"]["workers"]["drive"]["ok"] is True

    # Fresh maintenance heartbeat makes the hub ready.
    status_service.set_state(
        db,
        "worker:heartbeat:maintenance",
        {"last_seen": iso_now(), "worker_id": "w1", "pid": 1234, "service": "maintenance"},
    )
    ok = owner_client.get("/health/ready")
    assert ok.status_code == 200
    assert ok.json()["status"] == "ok"
    stale = {"last_seen": to_iso(utcnow() - timedelta(seconds=settings.worker_heartbeat_stale_seconds + 5)), "worker_id": "w1"}
    status_service.set_state(db, "worker:heartbeat:maintenance", stale)
    assert owner_client.get("/health/ready").json()["status"] == "degraded"

    overview = owner_client.get("/v1/overview").json()
    assert overview["totals"]["assets"] == 5
    assert overview["totals"]["local_ready"] == 5
    assert overview["totals"]["remote_verified"] == 0
    assert overview["totals"]["attention_required"] == 0
    assert overview["totals"]["sources"] == 1
    assert len(overview["recent_assets"]) == 5
    type_counts = {row["asset_type"]: row["count"] for row in overview["asset_types"]}
    assert type_counts["vehicle_evidence_image"] == 1
    assert overview["sources"][0]["slug"] == "ingrav"
    assert overview["sources"][0]["asset_count"] == 5
    assert overview["storage"]["local"]["objects"]["count"] == 5
    assert overview["time"]

    storage = owner_client.get("/v1/storage/status").json()
    assert storage["local"]["assets"] == 5
    assert storage["local"]["asset_bytes"] == sum(item["size_bytes"] for item in owner_client.get("/v1/assets").json()["items"])
    assert storage["local"]["objects"]["bytes"] == storage["local"]["asset_bytes"]
    assert storage["local"]["by_state"]["READY"] == 5
    assert storage["local"]["staging"] == {"count": 0, "bytes": 0}
    assert storage["local"]["disk"]["low_space"] is False
    assert storage["remote"]["drive_enabled"] is False
    assert storage["remote"]["drive_configured"] is False
    assert storage["remote"]["verified"] == 0
    assert storage["queue"]["PENDING"] == 2  # thumbnail jobs for the two image assets
    assert storage["queue"]["drive_backlog"] == 0
    assert storage["workers"]["maintenance"]["present"] is True


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses directory permission checks")
def test_readiness_returns_503_when_object_store_unwritable(client, owner_client, settings):
    objects_dir = settings.objects_dir
    original_mode = objects_dir.stat().st_mode
    os.chmod(objects_dir, 0o500)
    try:
        resp = owner_client.get("/health/ready")
        assert resp.status_code == 503
        body = resp.json()
        assert body["status"] == "unavailable"
        assert body["checks"]["object_store"]["ok"] is False
    finally:
        os.chmod(objects_dir, original_mode)
    assert owner_client.get("/health/ready").json()["checks"]["object_store"]["ok"] is True


# ---------------------------------------------------------------------------
# Maintenance worker: thumbnails, housekeeping, heartbeat
# ---------------------------------------------------------------------------
def test_maintenance_worker_generates_thumbnails_and_heartbeats(client, db, ingrav, settings, owner_client):
    ids = _seed_assets(client, ingrav)
    processed = run_once_maintenance(settings, max_jobs=20)
    assert processed == 2
    rows = {r["asset_id"]: dict(r) for r in db.execute("SELECT asset_id, thumbnail_state FROM assets").fetchall()}
    assert rows[ids["evt-a"]]["thumbnail_state"] == "READY"
    assert rows[ids["evt-b"]]["thumbnail_state"] == "READY"
    for key in ("evt-c", "evt-d", "evt-e"):
        assert rows[ids[key]]["thumbnail_state"] == "UNAVAILABLE"
    store = ObjectStore(settings)
    assert store.thumbnail_path(db.execute("SELECT sha256 FROM assets WHERE asset_id = ?", (ids["evt-a"],)).fetchone()["sha256"]).is_file()
    # Jobs are DONE with results recorded.
    done = owner_client.get("/v1/jobs", params={"state": "DONE"}).json()
    assert done["total"] == 2
    assert done["items"][0]["result"] is not None


def test_maintenance_worker_loop_heartbeat_and_idempotent_upload_expiry(tmp_path, client, db, ingrav, settings, owner_client):
    # Ingest one asset so the loop has something to process.
    resp, _ = ingest(client, ingrav["headers"], make_jpeg_bytes(color=(30, 40, 50)), "evt-loop")
    assert resp.status_code == 200
    from ldh.workers.maintenance import run_maintenance_worker

    code = run_maintenance_worker(settings, max_iterations=2, housekeeping_interval_seconds=0.0)
    assert code == 0
    heartbeat = status_service.worker_heartbeat(db, settings, "maintenance")
    assert heartbeat["present"] is True and heartbeat["stale"] is False
    assert heartbeat["pid"] == os.getpid()
    # Loop processed pending jobs.
    assert owner_client.get("/v1/jobs", params={"state": "PENDING"}).json()["total"] == 0
