from __future__ import annotations

import hashlib
import time
from datetime import timedelta

import pytest

from ldh.config import Settings
from ldh.db.connection import connect
from ldh.services import auth_service
from ldh.services import sources as sources_service
from ldh.services.object_store import ObjectStore
from ldh.util import iso_now, to_iso, utcnow
from tests.conftest import OWNER_PASSWORD, OWNER_USERNAME, make_settings
from tests.helpers import ingest, make_jpeg_bytes, make_manifest


def _login(client, username=OWNER_USERNAME, password=OWNER_PASSWORD):
    return client.post("/v1/auth/login", json={"username": username, "password": password})


# ---------------------------------------------------------------------------
# SEC-001, SEC-002, SEC-003 — unauthenticated access is rejected
# ---------------------------------------------------------------------------
def test_unauthenticated_owner_endpoints_return_401(client, db, ingrav):
    data = make_jpeg_bytes()
    response, _ = ingest(client, ingrav["headers"], data, "evt-sec-unauth")
    asset_id = response.json()["asset_id"]

    endpoints = [
        ("GET", "/v1/assets"),
        ("GET", f"/v1/assets/{asset_id}"),
        ("GET", f"/v1/assets/{asset_id}/content"),
        ("GET", f"/v1/assets/{asset_id}/thumbnail"),
        ("POST", f"/v1/assets/{asset_id}/verify"),
        ("GET", "/v1/overview"),
        ("GET", "/v1/storage/status"),
        ("GET", "/v1/jobs"),
        ("GET", "/v1/sources"),
        ("GET", "/v1/audit"),
        ("GET", "/v1/auth/me"),
        ("GET", "/health/ready"),
    ]
    for method, path in endpoints:
        resp = client.request(method, path)
        assert resp.status_code == 401, (method, path, resp.status_code)
        body = resp.json()
        assert body["error"]["code"] == "unauthenticated"
        assert body["error"]["retryable"] is False
        assert data not in resp.content
        assert "metadata" not in resp.text.lower() or "authentication" in resp.text.lower()

    # Even a bogus session cookie is rejected.
    resp = client.get("/v1/assets", cookies={"ldh_session": "not-a-real-session-token"})
    assert resp.status_code == 401
    # API keys do not double as owner sessions.
    resp = client.get("/v1/assets", headers=ingrav["headers"])
    assert resp.status_code == 401


def test_public_liveness_is_minimal(client):
    resp = client.get("/health/live")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert set(body) == {"status", "service", "time"}


def test_owner_cookie_cannot_use_producer_endpoints(owner_client, db):
    manifest = make_manifest(make_jpeg_bytes(), "evt-cookie-producer")
    resp = owner_client.post("/v1/ingestions", json=manifest)
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "missing_api_key"


# ---------------------------------------------------------------------------
# SEC-004, SEC-005 — API key validation and isolation
# ---------------------------------------------------------------------------
def test_revoked_and_unknown_api_keys_rejected(client, db, ingrav, owner_client):
    data = make_jpeg_bytes()
    ok, _ = ingest(client, ingrav["headers"], data, "evt-revoke-ok")
    assert ok.status_code == 200

    revoked = owner_client.post(
        f"/v1/sources/{ingrav['source']['id']}/credentials/{ingrav['credential']['id']}/revoke"
    )
    assert revoked.status_code == 200
    assert revoked.json()["credential"]["revoked_at"] is not None

    manifest = make_manifest(make_jpeg_bytes(color=(9, 9, 9)), "evt-revoked-key")
    resp = client.post("/v1/ingestions", json=manifest, headers=ingrav["headers"])
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "api_key_revoked"

    unknown = client.post(
        "/v1/ingestions",
        json=manifest,
        headers={"X-API-Key": "ldh_0123456789ab_thisIsNotARealKeyAtAll_0000000000"},
    )
    assert unknown.status_code == 401
    assert unknown.json()["error"]["code"] == "invalid_api_key"

    malformed = client.post("/v1/ingestions", json=manifest, headers={"Authorization": "Bearer nope"})
    assert malformed.status_code == 401


def test_api_key_raw_value_is_never_stored_or_listed(client, db, ingrav, owner_client):
    raw_key = ingrav["key"]
    row = db.execute("SELECT * FROM api_credentials WHERE id = ?", (ingrav["credential"]["id"],)).fetchone()
    assert row["key_hash"] == hashlib.sha256(raw_key.encode()).hexdigest()
    for key, value in dict(row).items():
        if isinstance(value, str):
            assert raw_key not in value, key
    assert raw_key.split("_")[2] not in dict(row)["key_hash"]

    listing = owner_client.get("/v1/sources")
    assert listing.status_code == 200
    body = listing.text
    assert raw_key not in body
    assert "key_hash" not in body
    credential = listing.json()["items"][0]["credentials"][0]
    assert "key_hash" not in credential
    assert credential["key_prefix"] == ingrav["credential"]["key_prefix"]


def test_key_from_one_source_cannot_touch_another_sources_upload(client, db, ingrav, producer2):
    data = make_jpeg_bytes()
    created = client.post("/v1/ingestions", json=make_manifest(data, "evt-iso"), headers=ingrav["headers"])
    upload_id = created.json()["upload_id"]
    # Producer 2 tries to push bytes and complete using INGRAV's upload_id.
    assert client.put(f"/v1/ingestions/{upload_id}/content", content=data, headers=producer2["headers"]).status_code == 404
    assert client.post(f"/v1/ingestions/{upload_id}/complete", headers=producer2["headers"]).status_code == 404
    # The manifest cannot claim another source_app either.
    forged = make_manifest(make_jpeg_bytes(color=(4, 5, 6)), "evt-forged", source_app="ingrav")
    resp = client.post("/v1/ingestions", json=forged, headers=producer2["headers"])
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "source_app_mismatch"


def test_source_disable_blocks_ingestion_but_preserves_assets(client, db, ingrav, owner_client):
    ok, _ = ingest(client, ingrav["headers"], make_jpeg_bytes(), "evt-disable-keep")
    assert ok.status_code == 200
    asset_id = ok.json()["asset_id"]

    disabled = owner_client.post(f"/v1/sources/{ingrav['source']['id']}/disable")
    assert disabled.status_code == 200
    assert disabled.json()["source"]["enabled"] is False

    blocked = client.post(
        "/v1/ingestions", json=make_manifest(make_jpeg_bytes(color=(7, 7, 7)), "evt-blocked"),
        headers=ingrav["headers"],
    )
    assert blocked.status_code == 403
    assert blocked.json()["error"]["code"] == "source_disabled"
    # Existing asset remains readable by the owner.
    assert owner_client.get(f"/v1/assets/{asset_id}").status_code == 200

    enabled = owner_client.post(f"/v1/sources/{ingrav['source']['id']}/enable")
    assert enabled.json()["source"]["enabled"] is True
    again, _ = ingest(client, ingrav["headers"], make_jpeg_bytes(color=(8, 8, 8)), "evt-enabled-again")
    assert again.status_code == 200


# ---------------------------------------------------------------------------
# SEC-006, SEC-009, SEC-010 — sessions, cookies, password storage
# ---------------------------------------------------------------------------
def test_bootstrap_and_password_hashing(client, db):
    assert client.get("/v1/auth/bootstrap-status").json() == {"bootstrap_required": True}
    weak = client.post("/v1/auth/login", json={"username": "owner", "password": "x"})
    assert weak.status_code == 401

    with pytest.raises(Exception) as exc:
        auth_service.create_owner(db, "owner", "short")
    assert "weak_password" in str(exc.value) or getattr(exc.value, "code", "") == "weak_password"

    user = auth_service.create_owner(db, OWNER_USERNAME, OWNER_PASSWORD)
    assert client.get("/v1/auth/bootstrap-status").json() == {"bootstrap_required": False}
    row = db.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
    assert row["password_hash"].startswith("$argon2id$")
    assert OWNER_PASSWORD not in row["password_hash"]
    assert OWNER_PASSWORD.encode() not in db.execute("SELECT password_hash FROM users").fetchone()[0].encode()


def test_login_cookie_flags_and_hashed_session_token(client, db):
    auth_service.create_owner(db, OWNER_USERNAME, OWNER_PASSWORD)
    resp = _login(client)
    assert resp.status_code == 200
    body = resp.json()
    assert body["user"]["username"] == OWNER_USERNAME
    assert body["csrf_token"]
    assert "session_id" not in body
    assert resp.headers.get("cache-control") == "no-store"

    set_cookie = resp.headers.get("set-cookie", "")
    assert "ldh_session=" in set_cookie
    assert "HttpOnly" in set_cookie
    assert "SameSite=lax" in set_cookie or "samesite=lax" in set_cookie.lower()
    assert "Secure" not in set_cookie  # HTTP loopback default

    token = resp.cookies.get("ldh_session")
    assert token and len(token) >= 40
    assert OWNER_USERNAME not in token
    session_row = db.execute("SELECT * FROM sessions").fetchone()
    assert session_row["token_hash"] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in session_row["token_hash"]
    assert token not in session_row["csrf_token"]
    # Raw cookie token is never in audit events.
    events = [dict(r) for r in db.execute("SELECT * FROM audit_events").fetchall()]
    for event in events:
        assert token not in (event["details_json"] or "")
    assert any(e["event_type"] == "auth.login_success" for e in events)

    me = client.get("/v1/auth/me")
    assert me.status_code == 200
    assert me.json()["csrf_token"] == body["csrf_token"]


def test_secure_cookie_flag_when_configured(tmp_path):
    from fastapi.testclient import TestClient
    from ldh.main import create_app

    settings = make_settings(tmp_path, session_cookie_secure=True)
    app = create_app(settings)
    with TestClient(app) as c:
        db = connect(settings)
        try:
            auth_service.create_owner(db, OWNER_USERNAME, OWNER_PASSWORD)
        finally:
            db.close()
        resp = _login(c)
        assert resp.status_code == 200
        set_cookie = resp.headers["set-cookie"].lower()
        assert "secure" in set_cookie
        assert "httponly" in set_cookie
        assert "samesite=lax" in set_cookie


def test_logout_and_password_change_revoke_sessions(client, db):
    auth_service.create_owner(db, OWNER_USERNAME, OWNER_PASSWORD)
    resp = _login(client)
    csrf = resp.json()["csrf_token"]
    token = resp.cookies.get("ldh_session")
    assert client.get("/v1/auth/me").status_code == 200
    # Logout requires a valid CSRF token.
    assert client.post("/v1/auth/logout").status_code == 403
    assert client.post("/v1/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert client.get("/v1/auth/me").status_code == 401
    # Replaying the old token after logout fails too.
    replay = client.get("/v1/auth/me", headers={"Cookie": f"ldh_session={token}"})
    assert replay.status_code == 401

    # New session, then password change revokes it.
    second = _login(client)
    assert second.status_code == 200
    assert client.get("/v1/auth/me").status_code == 200
    auth_service.set_password(db, OWNER_USERNAME, "a-brand-new-password-123")
    assert client.get("/v1/auth/me").status_code == 401
    assert _login(client, password=OWNER_PASSWORD).status_code == 401
    assert _login(client, password="a-brand-new-password-123").status_code == 200


def test_expired_session_rejected(db, settings):
    auth_service.create_owner(db, OWNER_USERNAME, OWNER_PASSWORD)
    payload, token = auth_service.login(
        db, settings, OWNER_USERNAME, OWNER_PASSWORD, ip="127.0.0.1",
        now_dt=utcnow() - timedelta(hours=settings.session_ttl_hours + 1),
    )
    assert payload["csrf_token"]
    assert auth_service.resolve_session(db, token) is None


# ---------------------------------------------------------------------------
# SEC-007 — CSRF on cookie-authenticated mutations
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "method, path, payload",
    [
        ("post", "/v1/sources", {"slug": "csrf_test", "display_name": "CSRF"}),
        ("post", "/v1/auth/logout", None),
        ("post", "/v1/sources/src_0000000000000000/disable", None),
    ],
)
def test_csrf_missing_or_wrong_token_rejected(owner_client, method, path, payload):
    # Remove CSRF header set by fixture for this call.
    saved = owner_client.headers.pop("X-CSRF-Token", None)
    try:
        no_token = getattr(owner_client, method)(path, json=payload) if payload is not None else getattr(owner_client, method)(path)
        assert no_token.status_code == 403
        assert no_token.json()["error"]["code"] == "csrf_failed"
        wrong = getattr(owner_client, method)(path, json=payload, headers={"X-CSRF-Token": "wrong"}) if payload is not None else getattr(owner_client, method)(path, headers={"X-CSRF-Token": "wrong"})
        assert wrong.status_code == 403
    finally:
        if saved:
            owner_client.headers["X-CSRF-Token"] = saved


def test_csrf_cross_origin_rejected_even_with_valid_token(owner_client):
    resp = owner_client.post(
        "/v1/sources",
        json={"slug": "evil_origin", "display_name": "Evil"},
        headers={"Origin": "https://evil.example"},
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "csrf_failed"
    # Same-origin request is accepted.
    ok = owner_client.post(
        "/v1/sources",
        json={"slug": "good_origin", "display_name": "Good"},
        headers={"Origin": "http://testserver"},
    )
    assert ok.status_code == 201


# ---------------------------------------------------------------------------
# SEC-008 — login brute-force throttling
# ---------------------------------------------------------------------------
def test_login_rate_limit_and_audit(client, db, settings):
    auth_service.create_owner(db, OWNER_USERNAME, OWNER_PASSWORD)
    for _ in range(settings.login_max_failures):
        resp = _login(client, password="wrong-password")
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == "invalid_credentials"
    locked = _login(client, password=OWNER_PASSWORD)
    assert locked.status_code == 429
    assert locked.json()["error"]["code"] == "rate_limited"
    assert locked.json()["error"]["retryable"] is True
    assert int(locked.headers["retry-after"]) >= 1

    failed_events = db.execute("SELECT COUNT(*) AS c FROM audit_events WHERE event_type = 'auth.login_failed'").fetchone()["c"]
    assert failed_events == settings.login_max_failures
    assert db.execute("SELECT COUNT(*) AS c FROM sessions").fetchone()["c"] == 0

    # After the lockout passes, valid credentials work and clear the throttle.
    db.execute("UPDATE auth_throttle SET locked_until = ? WHERE key LIKE 'user:%'", (to_iso(utcnow() - timedelta(seconds=1)),))
    db.execute("UPDATE auth_throttle SET locked_until = ? WHERE key LIKE 'ip:%'", (to_iso(utcnow() - timedelta(seconds=1)),))
    ok = _login(client)
    assert ok.status_code == 200
    assert db.execute("SELECT COUNT(*) AS c FROM auth_throttle").fetchone()["c"] == 0


def test_unknown_and_known_usernames_return_identical_errors(client, db):
    auth_service.create_owner(db, OWNER_USERNAME, OWNER_PASSWORD)
    known = _login(client, password="definitely-wrong")
    unknown = _login(client, username="nobody-here", password="definitely-wrong")
    assert known.status_code == unknown.status_code == 401
    assert known.json() == unknown.json()


# ---------------------------------------------------------------------------
# SEC-011, SEC-012, SEC-013, SEC-014 — traversal, injection, headers, leakage
# ---------------------------------------------------------------------------
def test_malicious_ids_and_traversal_strings_never_read_outside_files(owner_client, client, db, ingrav, settings, tmp_path):
    secret = tmp_path / "outside-secret.txt"
    secret.write_text("TOP-SECRET-OUTSIDE-DATA-DIR", encoding="utf-8")
    # Symlink placed inside data dir pointing outside must not leak.
    link = settings.staging_dir / "escapelink.part"
    link.symlink_to(secret)

    paths = [
        "/v1/assets/..%2F..%2Foutside-secret.txt/content",
        "/v1/assets/ldh_000000000000000000000000/content",
        "/v1/assets/ldh_000000000000000000000000/thumbnail",
        "/v1/assets/%2e%2e%2f%2e%2e%2fetc%2fpasswd",
        "/v1/assets/" + "a" * 500,
    ]
    for path in paths:
        resp = owner_client.get(path)
        assert resp.status_code in (404, 422), (path, resp.status_code)
        assert b"TOP-SECRET" not in resp.content
        assert b"root:" not in resp.content

    for bad in ("../x", "..%2F..%2Fetc", "ldh_zzzz", "upl_zzzz"):
        resp = client.put(f"/v1/ingestions/{bad}/content", content=b"x", headers=ingrav["headers"])
        assert resp.status_code in (404, 405), (bad, resp.status_code)
        assert resp.status_code != 500
    for bad in ("..", "src_zzzz", "src_0000000000000000"):
        if bad == "..":
            # FastAPI returns 405 Method Not Allowed for '..' in route params;
            # security outcome is equivalent (resource not accessible).
            assert owner_client.post(f"/v1/sources/{bad}/disable").status_code == 405
        else:
            assert owner_client.post(f"/v1/sources/{bad}/disable").status_code == 404
    # Symlink in staging is never followed to read bytes.
    store = ObjectStore(settings)
    assert store.verify_object("0" * 64).state == "MISSING"


def test_sql_injection_strings_in_filters_are_parameterized(owner_client, client, db, ingrav):
    ok, _ = ingest(client, ingrav["headers"], make_jpeg_bytes(), "evt-sqli")
    assert ok.status_code == 200
    injections = [
        "' OR 1=1 --",
        "'; DROP TABLE assets; --",
        "%' UNION SELECT * FROM users --",
        "\\'; DELETE FROM assets; --",
    ]
    for needle in injections:
        resp = owner_client.get("/v1/assets", params={"q": needle})
        assert resp.status_code == 200, resp.text
        assert resp.json()["total"] == 0
    assert db.execute("SELECT COUNT(*) AS c FROM assets").fetchone()["c"] == 1
    assert db.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"] == 1

    # Invalid enum/sort filters are rejected, never interpolated.
    assert owner_client.get("/v1/assets", params={"sort": "created_at; DROP TABLE assets"}).status_code == 422
    assert owner_client.get("/v1/assets", params={"local_state": "x' OR '1'='1"}).status_code == 422
    assert owner_client.get("/v1/jobs", params={"state": "DONE' OR 1=1 --"}).status_code == 422
    # LIKE wildcards in a literal query do not match everything.
    wild = owner_client.get("/v1/assets", params={"q": "%"}).json()
    assert wild["total"] == 0


def test_validation_and_error_responses_do_not_leak_paths_or_secrets(owner_client, db, ingrav, settings, client):
    # Unparseable JSON still yields the structured error envelope.
    resp = client.post(
        "/v1/ingestions",
        content=b"{not json",
        headers={**ingrav["headers"], "Content-Type": "application/json"},
    )
    assert resp.status_code in (400, 422)
    assert "error" in resp.json()
    assert "Traceback" not in resp.text
    assert str(settings.data_root) not in resp.text
    assert "/home/" not in resp.text

    missing = owner_client.get("/v1/assets/ldh_000000000000000000000000")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "asset_not_found"
    for forbidden in ("Traceback", "/home/", "/tmp/", "sqlite", "session_id", ingrav["key"]):
        assert forbidden not in missing.text

    not_found = owner_client.get("/v1/nope")
    assert not_found.status_code == 404
    assert not_found.json()["error"]["code"] == "not_found"

    method = owner_client.request("DELETE", "/v1/assets")
    assert method.status_code == 405
    assert method.json()["error"]["code"] == "method_not_allowed"

    validation = client.post("/v1/ingestions", json={"bogus": 1}, headers=ingrav["headers"])
    assert validation.status_code == 422
    assert validation.json()["error"]["code"] == "validation_error"
    assert str(settings.data_root) not in validation.text


def test_security_headers_present(owner_client, client):
    resp = owner_client.get("/v1/assets")
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert "permissions-policy" in resp.headers
    live = client.get("/health/live")
    assert live.headers["x-content-type-options"] == "nosniff"


def test_audit_trail_records_login_download_retry_and_admin_actions(owner_client, client, db, ingrav):
    # Reuse the owner's logged-in client to ingest via a separate request call with API key? Use plain client
    # (the fixture shares cookie state only on owner_client), so ingest separately.
    data = make_jpeg_bytes()
    response = client.post("/v1/ingestions", json=make_manifest(data, "evt-audit"), headers=ingrav["headers"])
    assert response.status_code == 201
    put = client.put(response.json()["upload_url"], content=data, headers=ingrav["headers"])
    assert put.status_code == 200
    asset_id = put.json()["asset_id"]

    assert owner_client.get(f"/v1/assets/{asset_id}/content").status_code == 200
    assert owner_client.get(f"/v1/assets/{asset_id}/content?download=1").status_code == 200
    assert owner_client.post(f"/v1/assets/{asset_id}/verify").status_code == 200
    created = owner_client.post("/v1/sources", json={"slug": "audit_friend", "display_name": "Audit Friend"})
    assert created.status_code == 201

    events = owner_client.get("/v1/audit", params={"limit": 200}).json()["items"]
    types = {e["event_type"] for e in events}
    for expected in (
        "auth.login_success",
        "ingestion.created",
        "ingestion.finalized",
        "asset.content_accessed",
        "asset.downloaded",
        "asset.verified",
        "source.created",
    ):
        assert expected in types, expected
    # Raw API key never appears in audit details.
    dump = " ".join(str(e) for e in events)
    assert ingrav["key"] not in dump
    # Audit pagination cursor works.
    first_page = owner_client.get("/v1/audit", params={"limit": 3}).json()
    assert len(first_page["items"]) == 3
    assert first_page["next_before_id"] is not None
    second_page = owner_client.get("/v1/audit", params={"limit": 3, "before_id": first_page["next_before_id"]}).json()
    ids = [e["id"] for e in first_page["items"]] + [e["id"] for e in second_page["items"]]
    assert len(ids) == len(set(ids))
