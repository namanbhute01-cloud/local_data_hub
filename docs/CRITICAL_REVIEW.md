# Local Data Hub — Critical Review

**Status:** Frozen per v1 contract; changes require schema version bump or new endpoint.

## 1. Architecture Review

### 1.1 Local-first, API-driven design
- The hub stores SHA-256 content-addressed objects in a local directory (`objects/sha256/<sha256[:2]>/<sha256>`).
- Google Drive is an **optional replica**, never a replacement for the local catalogue.
- Zero-byte artifacts are accepted; objects are never deleted in v1.
- Uploads that never complete expire after `LDH_UPLOAD_EXPIRY_HOURS` (default 24h); their placeholder asset rows are removed. If a verified object already exists, recovery finalizes instead of deleting.

### 1.2 Two-stage ingestion contract
- **Stage 1 — `POST /v1/ingestions`:** Manifest validation, idempotency key `(source_app, source_asset_id)` enforcement, returns `upload_id` and `asset_id`. Finalized assets are immutable; manifest corrections only accepted while asset is `RECEIVING`.
- **Stage 2 — `PUT /v1/ingestions/{upload_id}/content`:** Streamed bytes with SHA-256 verification. Mismatch → `422 checksum_mismatch` / `422 size_mismatch`; staging bytes removed; upload marked `FAILED`; failed upload ID cannot be reused. Success → atomic rename to hash-derived object path; asset finalized to `READY`.
- **Stage 3 — `POST /v1/ingestions/{upload_id}/complete`:** Idempotent confirmation. Returns `200` with finalized result. If upload not finalized → `409 upload_not_finalized` (`retryable: true`). Unknown/expired uploads → `404 upload_not_found`.

### 1.3 Content-addressed dedup
- Different assets with identical bytes share the stored object; each asset keeps its own provenance row.
- Objects are never deleted in v1.
- Concurrent duplicate submissions resolve to one logical asset via UNIQUE `(source_app, source_asset_id)` constraint.

### 1.4 Security model
- **Owner authentication:** Argon2id passwords via `pwdlib[argon2]`. Opaque server-side sessions; SHA-256 token hashes stored in DB. Cookies: `HttpOnly`, `SameSite=Lax`, `Secure` behind HTTPS.
- **CSRF:** Every cookie-authenticated state-changing request must send `X-CSRF-Token` matching session token, with same-origin `Origin` check.
- **Producer API keys:** `Authorization: Bearer ldh_<12hex>_<secret>` or `X-API-Key`. Keys stored only as SHA-256 hashes. Shown once; prefix/metadata only in responses. Rejected keys → `401`/`403`. Keys scoped to exactly one `source_app`; mismatch → `403 source_app_mismatch`.
- **Error envelope:** `{"error": {"code", "message", "retryable", "details"?}}`. No stack traces, host paths, or secrets in client-facing errors.
- **Security headers on all responses:** `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`, `Permissions-Policy: camera=(), microphone=(), geolocation=()`.
- **HTML CSP:** `default-src 'self'; img-src 'self' data: blob; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'`.
- **Asset content CSP:** `default-src 'none'; sandbox`.
- **Path traversal containment:** All ID/filename inputs validated; never resolve outside `data_dir/objects/`.
- **Login rate limiting:** Per IP + username window with exponential lockout. Failed logins return identical timing for unknown/known usernames.

### 1.5 Health and readiness
- `GET /health/live` — public, minimal `{status, service, time}`.
- `GET /health/ready` — owner session. Returns readiness JSON (200 `ok`/`degraded` or 503 `unavailable`). Not an error envelope on 503.
- Readiness checks: database, object store, disk headroom, worker heartbeats. `maintenance` always required; `drive` required only when `LDH_DRIVE_ENABLED=true`.

### 1.6 Jobs and workers
- SQLite job queue with `UNIQUE(job_type, asset_id)` dedup.
- `claim_next(conn, worker_id, job_types, lease_seconds)` with lease recovery.
- Exponential backoff + jitter on retry; max attempts configurable.
- Workers never delete local originals.
- Maintenance housekeeping: expires abandoned uploads, prunes bounded derived caches, reconciles interrupted work.

### 1.7 Backup and restore
- **Backup:** SQLite online backup API + object files + manifest with SHA-256 verification. Retention prunes old backups.
- **Restore:** Requires target data directory empty/non-existent. Verifies every backed-up object hash before reporting success. Does not overwrite existing directory.
- Drive-assisted restore: for remote-verified assets, fetch by saved remote ID and verify SHA-256 against catalogue.
- Without Drive credentials, hub still serves local objects honestly.

### 1.8 Google Drive provider (optional replica)
- `StorageProvider` protocol with `FakeDriveProvider` for tests; `GoogleDriveProvider` lazy-imports google libs.
- `PENDING → UPLOADING → VERIFIED` state machine; `RETRY_WAIT` on provider failure.
- Non-retryable auth failures fail the job without a retry loop.
- Remote retrieval fallback through authenticated media route with SHA-256 verification + bounded cache.
- `ldh drive-auth` OAuth bootstrap command; `ensure_root()` creates private root folder.
- No public sharing; test assets not shared with `anyone` or public domains by default.
- Drive disabled by default; live validation requires operator OAuth credentials.

### 1.9 Producer SDK (`sdk/ldh_client`)
- Stdlib-only Python package with `LDHClient`, `Outbox`, `build_manifest`.
- `ingest()` / `ingest_file()` / `complete_ingestion()` three-call workflow.
- Outbox: durable SQLite rows with exponential backoff, idempotent drain, transport errors include class name in `last_error`.
- Successful drain stops after first transport error; retries rows with exponential backoff.
- `Outbox.drain()`: `stop_after_first_transport_error=True` by default stops pass early; `LDHConnectionError: ...` format in `last_error`.
- SDK `ingest()` preserves origin `existing` flag; `POST complete` response always reports `existing=True`.

### 1.10 INGRAV integration (audit only, read-only)
- INGRAV clone at `/home/naman/automated_tracker` inspected; schema and evidence flow documented in `docs/INGRAV_INTEGRATION_AUDIT.md`.
- No INGRAV-side code changes applied in this repo.
- Exact stable source asset IDs, outbox design, and Drive integration findings recorded.

## 2. Known Deliberate Decisions (see `docs/CRITICAL_REVIEW.md` in repo root)
- `PUT content` verifies and finalizes atomically; `POST complete` is an idempotent confirmation/status call.
- Zero-byte artifacts accepted; `source_app` in manifest defaults to API key's registered app.
- Local deletion is not implemented anywhere in v1; object store is deduplicated by SHA-256.
- Uploads that never complete expire after `LDH_UPLOAD_EXPIRY_HOURS` and their placeholder asset rows are removed (cascade).

## 3. Release Gates (from `docs/VALIDATION.md` §15)
- Actual INGRAV integration audit completed and reviewed.
- Local ingestion and idempotency tests pass.
- Interrupted upload and process-kill recovery tests pass.
- Producer isolation tests pass with LDH offline and slow.
- Drive upload/download/checksum tests pass in a dedicated test folder.
- Local source files retained by default; no implicit delete path exists.
- Authentication and API-key isolation tests pass.
- Path traversal and CSRF tests pass.
- Backup and restore drill passes.
- Resource measurements meet agreed target-hardware budget.
- Localhost, LAN and Tailscale exposure match deployment policy.
- No public sharing, public tunnel or router port-forward configured.
- Logs and audit history inspectable without leaking secrets.
- Legacy Drive uploader ownership and cutover plan documented.
- Operator notes include service start/stop, credential rotation and recovery.
