from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .api import assets, audit as audit_api, auth, health, ingestions, jobs, sources, system
from .config import Settings, get_settings
from .db.connection import connect
from .db.migrations import init_db
from .logging_config import configure_logging
from .providers import build_provider
from .services import asset_catalogue, ingestion as ingestion_service
from .services.errors import LDHError
from .services.object_store import ObjectStore

logger = logging.getLogger(__name__)

FRONTEND_CSP = (
    "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; connect-src 'self'; frame-src 'self'; object-src 'none'; "
    "base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        configure_logging(settings, "api")
        init_db(settings)
        conn = connect(settings)
        try:
            # Single API process assumption (documented in OPERATIONS.md): any UPLOADING row
            # present at API startup was interrupted by a crash/restart and is reconciled now.
            stats = ingestion_service.recover_stale_uploads(conn, settings, lease_seconds=0)
            if any(stats.values()):
                logger.info("startup upload recovery: %s", stats)
            changed = asset_catalogue.reconcile_local_presence(conn, settings, ObjectStore(settings))
            if changed:
                logger.warning("startup reconciliation changed local state for %d asset(s)", changed)
        finally:
            conn.close()
        if getattr(app.state, "provider", None) is None and settings.drive_enabled:
            try:
                app.state.provider = build_provider(settings)
            except Exception:
                logger.exception("failed to initialise Google Drive provider")
                app.state.provider = None
        logger.info("Local Data Hub API started (env=%s)", settings.env)
        yield
        logger.info("Local Data Hub API stopping")

    app = FastAPI(
        title="Local Data Hub",
        description="Local-first, API-driven asset and evidence service.",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,  # custom self-hosted reference below (CSP-compliant, no external CDN)
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )
    app.state.settings = settings
    app.state.provider = None

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        content_type = response.headers.get("content-type", "")
        if content_type.startswith("text/html"):
            response.headers.setdefault("Content-Security-Policy", FRONTEND_CSP)
        return response

    # --- Exception handlers: structured, leak-free errors -------------------
    @app.exception_handler(LDHError)
    async def handle_ldh_error(_request: Request, exc: LDHError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_dict(), headers=exc.headers or None)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = []
        for err in exc.errors():
            errors.append(
                {
                    "loc": [str(part) for part in err.get("loc", [])],
                    "msg": str(err.get("msg", "")),
                    "type": str(err.get("type", "")),
                }
            )
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_error",
                    "message": "Request validation failed.",
                    "retryable": False,
                    "details": {"errors": errors},
                }
            },
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code_map = {
            400: "bad_request",
            401: "unauthenticated",
            403: "forbidden",
            404: "not_found",
            405: "method_not_allowed",
            413: "payload_too_large",
            429: "rate_limited",
        }
        code = code_map.get(exc.status_code, "http_error")
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": code, "message": str(exc.detail), "retryable": False}},
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(Exception)
    async def handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content={"error": {"code": "internal_error", "message": "Internal server error.", "retryable": True}},
        )

    # --- Routers ------------------------------------------------------------
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(ingestions.router)
    app.include_router(assets.router)
    app.include_router(jobs.router)
    app.include_router(sources.router)
    app.include_router(system.router)
    app.include_router(audit_api.router)

    # --- Self-hosted API reference (no external scripts or styles) ----------
    static_dir = Path(__file__).resolve().parent / "static"

    @app.get("/api/docs", include_in_schema=False)
    async def api_docs() -> FileResponse:
        return FileResponse(static_dir / "api_docs.html", media_type="text/html")

    @app.get("/api/docs/docs.css", include_in_schema=False)
    async def api_docs_css() -> FileResponse:
        return FileResponse(static_dir / "api_docs.css", media_type="text/css")

    @app.get("/api/docs/docs.js", include_in_schema=False)
    async def api_docs_js() -> FileResponse:
        return FileResponse(static_dir / "api_docs.js", media_type="application/javascript")

    # --- Compiled frontend (optional in development) ------------------------
    dist: Path = settings.frontend_dist_dir
    static_assets_dir = dist / "static"  # vite build.assetsDir = "static"
    if dist.is_dir() and (dist / "index.html").is_file():
        if static_assets_dir.is_dir():
            # Mounted at /static (not /assets) so the SPA routes /assets and
            # /assets/:assetId reach the fallback below instead of the static mount.
            app.mount("/static", StaticFiles(directory=str(static_assets_dir)), name="frontend-assets")

        @app.get("/{full_path:path}", include_in_schema=False)
        async def serve_spa(full_path: str) -> FileResponse:
            if full_path.startswith(("v1/", "health/", "api/")):
                raise StarletteHTTPException(status_code=404, detail="Not found")
            dist_resolved = dist.resolve()
            if full_path:
                candidate = (dist / full_path).resolve()
                if candidate.is_file() and candidate.is_relative_to(dist_resolved):
                    return FileResponse(candidate)
            return FileResponse(dist / "index.html", media_type="text/html")
    else:

        @app.get("/", include_in_schema=False)
        async def frontend_missing() -> JSONResponse:
            return JSONResponse(
                {
                    "service": "local-data-hub",
                    "version": __version__,
                    "message": "Frontend is not built. Run `npm install && npm run build` inside frontend/.",
                    "api_docs": "/api/docs",
                }
            )

    return app


app = create_app()
