from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from ldh.main import FRONTEND_CSP, create_app
from tests.conftest import make_settings


def _make_dist(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    (dist / "static").mkdir(parents=True)
    (dist / "index.html").write_text(
        '<!doctype html><html><head><script type="module" src="/static/app-abc123.js"></script></head><body><div id="root"></div></body></html>',
        encoding="utf-8",
    )
    (dist / "static" / "app-abc123.js").write_text("console.log('hub');", encoding="utf-8")
    (dist / "favicon.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>', encoding="utf-8")
    (tmp_path / "secret.txt").write_text("TOP-SECRET-OUTSIDE-DIST", encoding="utf-8")
    return dist


def test_compiled_spa_is_served_with_csp_and_spa_fallback(tmp_path: Path):
    dist = _make_dist(tmp_path)
    settings = make_settings(tmp_path, frontend_dist=dist)
    app = create_app(settings)
    with TestClient(app) as client:
        index = client.get("/")
        assert index.status_code == 200
        assert index.headers["content-type"].startswith("text/html")
        assert index.headers["content-security-policy"] == FRONTEND_CSP
        assert index.headers["x-content-type-options"] == "nosniff"
        assert index.headers["x-frame-options"] == "DENY"
        assert index.headers["referrer-policy"] == "no-referrer"
        assert "/static/app-abc123.js" in index.text

        # Built JS chunk is served as a static asset, not as the SPA shell.
        js = client.get("/static/app-abc123.js")
        assert js.status_code == 200
        assert "javascript" in js.headers["content-type"]
        assert js.text == "console.log('hub');"
        assert "content-security-policy" not in js.headers

        favicon = client.get("/favicon.svg")
        assert favicon.status_code == 200
        assert "image/svg" in favicon.headers["content-type"]

        # Deep links (including /assets/<id>) fall back to index.html.
        for path in ("/assets", "/assets/ldh_0123456789abcdef01234567", "/exports", "/sources", "/does/not/exist"):
            deep = client.get(path)
            assert deep.status_code == 200, path
            assert deep.headers["content-type"].startswith("text/html"), path
            assert deep.headers["content-security-policy"] == FRONTEND_CSP
            assert '<div id="root"></div>' in deep.text

        # Unknown API paths remain structured JSON 404s, never the SPA shell.
        for path in ("/v1/not-a-real-endpoint", "/health/nope", "/api/nope"):
            missing = client.get(path)
            assert missing.status_code == 404, path
            assert missing.headers["content-type"].startswith("application/json")
            assert missing.json()["error"]["code"] == "not_found"

        # Path traversal cannot escape the compiled dist directory: either the
        # request falls back to the SPA shell or is rejected, never the outside file.
        for path in ("/%2e%2e/secret.txt", "/static/%2e%2e/%2e%2e/secret.txt", "/..%2fsecret.txt"):
            escaped = client.get(path)
            assert escaped.status_code in (200, 404), path
            assert "TOP-SECRET-OUTSIDE-DIST" not in escaped.text, path


def test_self_hosted_api_docs_are_csp_compliant(tmp_path: Path):
    dist = _make_dist(tmp_path)
    settings = make_settings(tmp_path, frontend_dist=dist)
    app = create_app(settings)
    with TestClient(app) as client:
        docs = client.get("/api/docs")
        assert docs.status_code == 200
        assert docs.headers["content-type"].startswith("text/html")
        assert docs.headers["content-security-policy"] == FRONTEND_CSP
        # No third-party CDN, external font, or inline script/style is needed by the docs page.
        assert "https://" not in docs.text and "http://" not in docs.text
        assert "cdn" not in docs.text.lower()
        assert "<script>" not in docs.text
        assert "onclick=" not in docs.text.lower()
        assert 'src="/api/docs/docs.js"' in docs.text
        assert 'href="/api/docs/docs.css"' in docs.text

        css = client.get("/api/docs/docs.css")
        assert css.status_code == 200
        assert css.headers["content-type"].startswith("text/css")
        assert "http://" not in css.text and "https://" not in css.text
        assert "@import" not in css.text

        js = client.get("/api/docs/docs.js")
        assert js.status_code == 200
        assert "javascript" in js.headers["content-type"]
        assert "http://" not in js.text and "https://" not in js.text
        assert "eval(" not in js.text
        assert "innerHTML" not in js.text

        spec = client.get("/api/openapi.json")
        assert spec.status_code == 200
        payload = spec.json()
        assert "/v1/ingestions" in payload["paths"]
        assert "/health/live" in payload["paths"]


def test_unbuilt_frontend_returns_instructions(tmp_path: Path):
    settings = make_settings(tmp_path, frontend_dist=tmp_path / "missing-dist")
    app = create_app(settings)
    with TestClient(app) as client:
        response = client.get("/")
        assert response.status_code == 200
        payload = response.json()
        assert payload["service"] == "local-data-hub"
        assert payload["api_docs"] == "/api/docs"
        # Unknown paths without a build still produce structured JSON errors.
        missing = client.get("/assets")
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "not_found"
