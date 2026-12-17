# Local Data Hub — API Contract (v1)

**Status:** Frozen implementation contract for LDH v1  
**Base URL:** `http://127.0.0.1:8787` in local development (private Tailscale Serve HTTPS in deployment)  
**Machine-readable schema:** `GET /api/openapi.json` (human reference: `GET /api/docs`, self-hosted, no external assets)  
**Producer SDK:** `sdk/ldh_client` (stdlib-only Python)

This document freezes the generic asset manifest and REST behavior consumed by producers, the owner UI, and the INGRAV adapter. Domain logic stays in producers; LDH never reads producer databases.

---

## 1. Conventions

- **JSON bodies** use `snake_case`. Timestamps are UTC ISO-8601 strings (e.g. `2026-12-18T00:00:00.000Z`); date-only filters (`YYYY-MM-DD`) are accepted for asset `created_from`/`created_to` and interpreted in UTC.
- **IDs**:
  - asset: `ldh_<24 lowercase hex>` — `^ldh_[0-9a-f]{24}$`
  - upload: `upl_<32 lowercase hex>` — `^upl_[0-9a-f]{32}$`
  - job: `job_<24 lowercase hex>` — `^job_[0-9a-f]{24}$`
  - source: `src_<16 lowercase hex>` — `^src_[0-9a-f]{16}$`
  - credential: `key_<16 lowercase hex>` — `^key_[0-9a-f]{16}$`
  - API key (raw, shown once): `ldh_<12 lowercase hex>_<secret>`
- **Pagination envelope** (assets, jobs): `{ "items": [...], "page": 1, "limit": 24, "total": 0, "pages": 0, "has_next": false }`. `limit` is server-capped at 100.
- **Audit paging** uses descending numeric IDs with `before_id` cursor (see §7).
- **CORS** is not enabled; browser access is same-origin only.

### 1.1 Structured errors

All errors (including 404 on unknown API paths and validation errors) return:

```json
{
  "error": {
    "code": "checksum_mismatch",
    "message": "Human-readable message.",
    "retryable": false,
    "details": {}
  }
}
```

`details` is optional. Validation errors use HTTP `422` with `code: "validation_error"` and `details.errors: [{"loc": [...], "msg": "...", "type": "..."}]`. No error body contains stack traces, host filesystem paths, secrets, tokens, or raw host configuration.

Common codes (all implemented; see `backend/ldh` for the authoritative set): `validation_error`, `invalid_filter`, `metadata_too_large`, `metadata_too_deep`, `unauthenticated`, `invalid_credentials`, `rate_limited`, `csrf_failed`, `forbidden`, `missing_api_key`, `invalid_api_key`, `api_key_revoked`, `insufficient_scope`, `source_app_mismatch`, `source_disabled`, `source_not_found`, `source_exists`, `invalid_slug`, `invalid_display_name`, `credential_not_found`, `upload_not_found`, `upload_not_finalized`, `upload_not_active`, `upload_in_progress`, `upload_interrupted`, `checksum_mismatch`, `size_mismatch`, `payload_too_large`, `idempotency_conflict`, `asset_not_found`, `content_unavailable`, `remote_unavailable`, `thumbnail_not_available`, `drive_not_configured`, `drive_credentials_missing`, `local_object_not_ready`, `job_not_found`, `job_not_retryable`, `storage_full`, `storage_error`, `storage_permission_denied`, `backup_failed`, `invalid_backup`, `backup_corrupt`, `not_found`, `method_not_allowed`, `bad_request`, `internal_error`.

`rate_limited` and `upload_in_progress` responses include `Retry-After: <seconds>`.

---

## 2. Authentication and security

### 2.1 Owner browser session

- `POST /v1/auth/login` with `{"username": "...", "password": "..."}` verifies an Argon2id password hash and sets the opaque session cookie:
  - name: `LDH_SESSION_COOKIE_NAME` (default `ldh_session`)
  - `HttpOnly`, `SameSite=Lax`, `Path=/`, `Secure` when `LDH_SESSION_COOKIE_SECURE=true` (must be `true` behind HTTPS/Tailscale Serve)
  - server stores only a SHA-256 hash of the session token.
- Login response: `{"user": {"id", "username"}, "csrf_token": "...", "expires_at": "..."}` with `Cache-Control: no-store`. `session_id` is removed from the login payload.
- `GET /v1/auth/me` returns the same fields plus `session_id`.
- **CSRF:** every cookie-authenticated state-changing request (`POST`, `PUT`, `DELETE`) must send `X-CSRF-Token` equal to the session's CSRF token and must have a same-origin `Origin` (when present) matching the request host. Failures return `403 csrf_failed`. Login itself is exempt.
- Failed logins return `401 invalid_credentials` and are rate-limited per client IP + username window with exponential lockout, returning `429 rate_limited` (`Retry-After`) and audit events; unknown and known usernames return identical failure bodies and dummy Argon2 verification.
- Logout (`POST /v1/auth/logout`, CSRF-protected) revokes the session server-side and clears the cookie. Password changes revoke all sessions.
- `GET /v1/auth/bootstrap-status` (public) → `{"bootstrap_required": true|false}`; owner accounts are created only via `ldh create-owner` (no default password).
- New sessions may only be created by the owner CLI on the host. Only the owner role exists in v1.

### 2.2 Producer API keys

- `Authorization: Bearer ldh_<prefix>_<secret>` (or `X-API-Key: ldh_...`) on every `/v1/ingestions*` request.
- Keys are scoped to exactly one source app, stored only as SHA-256 hashes, and are listed with prefix/metadata only (never the raw value or hash).
- Rejected keys/sources: missing key → `401 missing_api_key`, malformed/unknown key → `401 invalid_api_key`, revoked key → `401 api_key_revoked`, disabled source → `403 source_disabled`, missing scope → `403 insufficient_scope`. Wrong-source upload IDs return `404 upload_not_found`.
- Owner session cookies are **not** accepted on producer endpoints; producer keys are **not** accepted on owner endpoints.
- Manifest `source_app`: optional; if omitted it defaults to the API key's source app. If supplied and different from the key's source app → `403 source_app_mismatch`. No cross-source asset or upload access is possible.

### 2.3 Response security headers

- All responses: `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`, `Permissions-Policy: camera=(), microphone=(), geolocation=()`.
- HTML responses (owner SPA and `/api/docs`): `Content-Security-Policy: default-src 'self'; img-src 'self' data: blob; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'`. The compiled frontend has no inline scripts and loads no external fonts/scripts; `/api/docs` is self-hosted for the same reason.
- Asset content and thumbnail responses additionally set `Content-Security-Policy: default-src 'none'; sandbox` and safe `Content-Disposition` (see §5.3).

---

## 3. Producer ingestion

### 3.1 Manifest schema

`POST /v1/ingestions` accepts a JSON manifest (`extra="forbid"`):

| Field | Type | Required | Constraints |
|---|---|---|---|
| `schema_version` | string | yes | must be `"1.0"` |
| `source_app` | string | no | slug `^[a-z0-9][a-z0-9_-]{1,62}$`; defaults to key's app; mismatch → 403 |
| `source_asset_id` | string | yes | 1..200 chars, no control characters; stable idempotency key within the source app |
| `source_record_id` | string | no | ≤200 chars, no control chars; empty → null |
| `asset_type` | string | yes | `^[a-z][a-z0-9_]{1,63}$` (generic, producer-defined, e.g. `vehicle_evidence_image`, `detection_csv`) |
| `filename` | string | yes | non-blank, ≤1024 chars; normalized for display/download only (path components stripped); object path is hash-derived |
| `mime_type` | string | yes | valid `type/subtype`, normalized lowercase; validated length; active types are never rendered inline |
| `size_bytes` | integer | yes | strict integer ≥ 0, ≤ `LDH_MAX_UPLOAD_BYTES`; zero-byte artifacts are accepted |
| `sha256` | string | yes | exactly 64 lowercase hex chars, SHA-256 of raw bytes |
| `created_at` | string | no | ISO-8601 timestamp; defaults to server receive time |
| `tags` | array[string] | no | ≤32 unique tags, each 1..64 chars, no control chars |
| `metadata` | object | no | JSON-serializable (no NaN/Infinity), ≤ `LDH_MAX_METADATA_BYTES` (16 KiB default), depth ≤ `LDH_MAX_METADATA_DEPTH` (5) |
| `source_url` | string | no | `http(s)` URL ≤2048 chars; treated as opaque producer-provided reference |

Metadata is stored as supplied by the producer. LDH does not verify domain claims (e.g. camera, class, confidence).

### 3.2 Two-stage flow

**Stage 1 — create ingestion:** `POST /v1/ingestions`

Response `201` for a new upload, `200` for an idempotent replay/restage:

```json
{
  "asset_id": "ldh_…",
  "upload_id": "upl_…",
  "state": "RECEIVING | READY | UPLOADING | FAILED | EXPIRED",
  "existing": false,
  "upload_url": "/v1/ingestions/upl_…/content",
  "complete_url": "/v1/ingestions/upl_…/complete",
  "asset": {
    "asset_id": "ldh_…", "source_app": "ingrav", "source_asset_id": "EV-…",
    "asset_type": "vehicle_evidence_image", "filename": "truck.jpg",
    "mime_type": "image/jpeg", "size_bytes": 12345, "sha256": "…",
    "local_state": "RECEIVING | READY | …", "remote_state": "NOT_CONFIGURED | PENDING | …"
  },
  "error": null // or {"code": "...", "message": "..."} when the upload attempt failed
}
```

Semantics for `(source_app, source_asset_id)`:

- **New key:** creates a `RECEIVING` placeholder asset (hidden from owner listings) and a staged upload.
- **Existing finalized asset, same `sha256` and `size_bytes`:** returns `200` with the existing asset/upload status (`existing: true`). A finalized asset is immutable; manifest corrections are only accepted while the asset is still an unfinalized `RECEIVING` placeholder.
- **Existing key with different `sha256` or `size_bytes`:** `409 idempotency_conflict`; the original asset is never overwritten. `details` includes `asset_id`, `existing_sha256`, `existing_size_bytes`.
- **Existing unfinalized placeholder:** a new POST reuses the same `asset_id` and valid existing active upload, or creates a fresh upload and corrects the manifest (audited as `ingestion.manifest_corrected`). Superseded upload attempts become `FAILED` with `error_code: "superseded"`.
- **Expired upload markers** older than `LDH_UPLOAD_EXPIRY_HOURS` are reconciled by the maintenance worker/startup recovery. Abandoned placeholders with no verified object are deleted (with their stages). If a verified object for the declared hash already exists (crash around finalize), recovery finalizes the asset instead of deleting it.

**Stage 2 — upload bytes:** `PUT <upload_url>` (same API key, same source app)

- Request body is the raw file bytes (`Content-Type: application/octet-stream` recommended); streamed to a random staging file with bounded memory; size is enforced while streaming. Exceeding the declared `size_bytes` → `422 size_mismatch`; exceeding `LDH_MAX_UPLOAD_BYTES` → `413 payload_too_large` (note: `size_bytes` above the configured maximum is already rejected at manifest creation with `413 payload_too_large`).
- The server hashes while streaming and fsyncs the staging file. On size or checksum mismatch: `422 size_mismatch` / `422 checksum_mismatch[]` (with `details.upload_id`, plus `actual_sha256` for checksum mismatch); staging bytes are removed; the upload attempt is marked `FAILED` and the asset stays `RECEIVING` (never visible/ready). The failed upload ID cannot be reused (`409 upload_not_active` retryable=false); retrying requires `POST /v1/ingestions` again, which creates a fresh upload for the same asset.
- On success: the staged file is atomically moved (same filesystem, fsync) to the hash-derived object path `objects/sha256/<first2>/<next2>/<sha256>` (idempotent if identical bytes already exist), the local location is marked `READY`, the asset is finalized, and **`200`** is returned with the ingestion result (`existing` reports whether this asset/object already existed).
- **`PUT content` verifies and finalizes atomically.** A crash before rename leaves an `UPLOADING` row that recovery resets to `RECEIVING`; a client disconnect resets it immediately and returns `408 upload_interrupted` (`retryable: true`, safe to retry the same upload). A crash after rename is detected because the verified object exists for the expected hash and is finalized on recovery.
- Replaying `PUT` on an already-finalized upload returns `200` with the finalized result (`existing: true`).
- If the same upload is already `UPLOADING` in another request → `409 upload_in_progress` (`retryable: true`, `Retry-After`).
- Disk full / storage write failures → `507 storage_full` (`retryable: true`); write permission failures → `500 storage_permission_denied` (`retryable: false`); no asset becomes ready, existing objects stay intact.

**Stage 3 — complete / confirm:** `POST <complete_url>` (same API key)

- Idempotent confirmation/status call. If the upload was finalized (and asset ready) → `200` with the ingestion result, always reporting `existing: true`. It never uploads or modifies bytes.
- If the upload is not finalized yet → `409 upload_not_finalized`; `retryable` is `true` while an upload attempt is still active (`RECEIVING`/`UPLOADING`) and `false` for failed/expired attempts (`details` include `upload_id`, `asset_id`, `state`, `error_code`). Producers may safely call this after an ambiguous PUT outcome.
- Unknown uploads or uploads belonging to a different source app → `404 upload_not_found`.

Successful ingestion response body (PUT 201 / POST complete 200):

```json
{
  "asset_id": "ldh_…",
  "upload_id": "upl_…",
  "state": "READY",
  "existing": true,
  "upload_url": "/v1/ingestions/upl_…/content",
  "complete_url": "/v1/ingestions/upl_…/complete",
  "asset": { /* asset item shape */ },
  "error": null
}
```

All ingestion responses include `Cache-Control: no-store`.

### 3.3 Idempotency, concurrency, deduplication

- Idempotency key is `(source_app_id, source_asset_id)` enforced by a database UNIQUE constraint; concurrent duplicate submissions resolve to one logical asset.
- Content-addressed dedup is at the **object** level: different assets with identical bytes share the stored object; each asset keeps its own provenance/location row. Objects are never deleted in v1.
- Failed validation/checksum/size checks never create or modify catalogue readiness.
- Transient failures (`retryable: true`, 5xx, 409 in-progress) should be retried with exponential backoff using the same manifest/upload. Producer SDK implements retries/backoff honoring `Retry-After`.

---

## 4. Health and system endpoints

| Method & path | Auth | Description |
|---|---|---|
| `GET /health/live` | public | `{"status":"ok","service":"local-data-hub","time":"…"}` minimal liveness |
| `GET /health/ready` | owner session | Readiness JSON body with HTTP 200 (`ok`/`degraded`) or 503 (`unavailable`); **not** an error envelope on 503 |
| `GET /v1/overview` | owner | Dashboard totals, sources, asset types, recent assets, storage snapshot, time |
| `GET /v1/storage/status` | owner | Local storage/caches/disk, Drive replica summary, queue counts, worker heartbeats, backup summary |

Readiness body:

```json
{
  "status": "ok | degraded | unavailable",
  "checks": {
    "database": {"ok": true, "schema_version": 1},
    "object_store": {"ok": true},
    "disk": {"ok": true, "free_bytes": 123, "min_free_bytes": 456},
    "workers": {
      "maintenance": {"name": "maintenance", "present": true, "stale": false, "last_seen": "…", "age_seconds": 1.2, "worker_id": "…", "pid": 123, "required": true, "ok": true},
      "drive": {"name": "drive", "present": false, "stale": false, "last_seen": null, "age_seconds": null, "required": false, "ok": true}
    }
  },
  "time": "…"
}
```

- `unavailable` (503) only when the database or object store check fails.
- `degraded` (200) for low disk headroom or missing/stale required worker heartbeats (`maintenance` always required; `drive` required only when `LDH_DRIVE_ENABLED=true`).

Storage status includes `backups: {count, latest: {backup_name, created_at, assets_count, objects_count, missing_objects} | null}` scanned from the default backups folder. Host paths and remote Drive locators are never included.

---

## 5. Asset catalogue (owner session)

### 5.1 Asset item and detail shapes

List item:

```json
{
  "asset_id": "ldh_…",
  "source_app": "ingrav",
  "source_asset_id": "EV-…",
  "asset_type": "vehicle_evidence_image",
  "filename": "truck.jpg",
  "mime_type": "image/jpeg",
  "size_bytes": 12345,
  "sha256": "…",
  "tags": ["truck"],
  "created_at": "…",
  "received_at": "…",
  "availability": {"local": true, "google_drive": false},
  "local_state": "READY | MISSING | CORRUPT",
  "remote_state": "NOT_CONFIGURED | NOT_UPLOADED | PENDING | UPLOADING | RETRY_WAIT | VERIFIED | FAILED | MISSING | CORRUPT",
  "summary_state": "LOCAL_ONLY | LOCAL_AND_REMOTE | REMOTE_ONLY | ATTENTION_REQUIRED",
  "thumbnail": {"state": "…", "available": true, "url": "/v1/assets/ldh_…/thumbnail"},
  "urls": {"detail": "…", "content": "…", "download": "…?download=true", "thumbnail": "…"}
}
```

Detail (`GET /v1/assets/{asset_id}`) adds:

- `source_record_id`, `source_url`, `source_created_at`, `metadata`, `updated_at`
- `integrity: {sha256, local_verified_at, remote_verified_at}`
- `locations: [{provider, state, size_bytes, sha256, md5, verified_at, last_checked_at, updated_at}]` — never provider-internal file IDs, folder IDs, or filesystem paths.

Unknown/malformed asset IDs return `404 asset_not_found`.

### 5.2 Listing and filters

`GET /v1/assets` — owner session.

Query parameters:

| Parameter | Description |
|---|---|
| `page` (≥1, default 1), `limit` (1..100, default 24) | server-side pagination |
| `source_app` | source slug |
| `asset_type` | exact type |
| `tag` | exact tag membership |
| `q` | search across filename, asset ID, source asset ID, source record ID |
| `mime_type` | exact MIME |
| `mime_family` | one of `csv`, `json`, `exports` (csv+json), `image`, `video`, `pdf`, `text`; invalid → `422 invalid_filter` |
| `local_state` | `READY`, `MISSING`, `CORRUPT` |
| `remote_state` | remote state value |
| `summary` | `LOCAL_ONLY`, `LOCAL_AND_REMOTE`, `REMOTE_ONLY`, `ATTENTION_REQUIRED` |
| `created_from`, `created_to` | ISO date/timestamp bounds (date-only inclusive day; UTC) |
| `sort` | `newest` (default) or `oldest`, stable tie-break by asset ID |

### 5.3 Content, download and thumbnail

- `GET /v1/assets/{asset_id}/content` — inline preview for safe types only: `image/jpeg`, `image/png`, `image/webp`, `image/gif`, `image/bmp`, `image/tiff`, `application/pdf`, `text/plain`. Everything else (including CSV, JSON, HTML, SVG, office docs) is served as `application/octet-stream` with `Content-Disposition: attachment`. `download=true` always forces attachment (`asset.downloaded` audit event vs `asset.content_accessed`).
- `GET /v1/assets/{asset_id}/thumbnail` — JPEG thumbnail for image assets (generated lazily/queued; `404 thumbnail_not_available` otherwise).
- Both endpoints require an owner session; responses include `ETag: "<sha256>"` (content), `nosniff`, sandbox CSP, and never expose host paths.
- Content resolution order: verified local object → verified Drive replica fetched via provider with SHA-256 verification into bounded `cache/remote-media` → `404 content_unavailable` / `503 remote_unavailable` / `502` on remote checksum mismatch (marks remote `CORRUPT`, audited). Local `MISSING`/`CORRUPT` states are detected and updated with audit events (`asset.local_missing_detected`, `asset.local_state_changed`).

### 5.4 Verify and replicate

- `POST /v1/assets/{asset_id}/verify` (CSRF) — re-hashes the local object, updates local state READY/MISSING/CORRUPT, records `asset.verified` (and state-change events), returns `{asset_id, state, previous_state, expected_sha256, actual_sha256, expected_size_bytes, actual_size_bytes, checked_at}`.
- `POST /v1/assets/{asset_id}/replicate` (CSRF) — returns `202 {queued, remote_state, asset_id, job_id?}`. `queued: false` when already `VERIFIED`. Errors: `409 drive_not_configured` when Drive disabled; `409 local_object_not_ready` when local state is not `READY`. Enqueues `drive_upload` job (`replace=false` if already pending/uploading/retry-wait).
- Local deletion is never offered or triggered in v1.

---

## 6. Sources, credentials, jobs (owner session)

### 6.1 Sources and API keys

- `GET /v1/sources` → `{"items": [{id, slug, display_name, description, enabled, created_at, updated_at, disabled_at, asset_count, last_ingestion_at, credentials: [{id, key_prefix, label, scopes, created_at, revoked_at, last_used_at}], active_credentials}]}`. `scopes` is `"ingest"` in v1. Raw keys/hashes are never returned here.
- `POST /v1/sources` (CSRF) body `{slug, display_name, description?}` → `201` created source record `{id, slug, display_name, description, enabled, created_at, updated_at, disabled_at}`. Invalid slug/display name → `422 invalid_slug` / `invalid_display_name`; duplicate slug → `409 source_exists`.
- `POST /v1/sources/{source_id}/credentials` (CSRF) body `{label?}` → `201 {credential, api_key, warning}` — `api_key` is shown only here/CLI once.
- `POST /v1/sources/{source_id}/credentials/{credential_id}/revoke` (CSRF) → `{credential}`; idempotent/error mapping per service rules (`404 credential_not_found`).
- `POST /v1/sources/{source_id}/enable` / `disable` (CSRF) → `{source}`. Disabling blocks ingestion immediately (`403 source_disabled`) but retains all existing assets and keys; no source or asset deletion API exists in v1.

### 6.2 Jobs

- `GET /v1/jobs?state=&job_type=&asset_id=&page=&limit=` (owner) → paginated job items: `{job_id, job_type, asset_id, payload, state, attempts, max_attempts, priority, available_at, lease_owner, lease_expires_at, last_error, result, created_at, updated_at, finished_at, asset_filename, asset_type, source_app}`. `state` ∈ `PENDING`, `LEASED`, `DONE`, `FAILED`, `CANCELLED`; invalid → `422 invalid_filter`.
- Job types: `thumbnail`, `integrity_check`, `drive_upload`, `drive_verify`.
- `POST /v1/jobs/{job_id}/retry` (CSRF) → `{job}` (resets `FAILED` → `PENDING`, attempts reset, audited `job.retried`). Errors: `404 job_not_found`, `409 job_not_retryable`, `409 drive_not_configured` for drive jobs while Drive is disabled.
- Queue deduplicates by `UNIQUE(job_type, asset_id)`; retry/backoff uses exponential delay with jitter; leases are reclaimed by workers/startup.

---

## 7. Audit (owner session)

`GET /v1/audit?limit=50&before_id=&event_type=&asset_id=` → `{items: [{id, occurred_at, event_type, actor_type, actor_id, asset_id, source_app_id, ip, details}], next_before_id}`. Newest first; `limit` 1..200. Secrets/passwords/raw keys/tokens are never recorded. Event types recorded include:

- `auth.login_success`, `auth.login_failed`, `auth.logout`
- `source.created`, `source.enabled`, `source.disabled`, `source.key_created`, `source.key_revoked`
- `ingestion.created`, `ingestion.finalized`, `ingestion.idempotency_conflict`, `ingestion.failed`, `ingestion.expired`, `ingestion.interrupted`, `ingestion.recovered`, `ingestion.manifest_corrected`
- `asset.content_accessed`, `asset.downloaded`, `asset.verified`, `asset.replication_requested`, `asset.local_state_changed`, `asset.local_missing_detected`, `asset.remote_verified`, `asset.remote_failed`, `asset.remote_missing`, `asset.remote_corrupt`, `asset.remote_retry_scheduled`
- `job.retried`, `maintenance.integrity_scan`, `backup.created`, `backup.restored`

---

## 8. Job ordering and side effects

- Successful ingestion enqueues `thumbnail` (for supported image types, subject to `LDH_THUMBNAIL_MAX_SOURCE_BYTES`) and, when Drive is enabled, `drive_upload` for the asset's object. Workers never block the ingestion request.
- Claiming work uses a SQLite write transaction with `BEGIN IMMEDIATE`-style locking, `worker_id`, and lease expiry; expired leases are recoverable. Heartbeats are stored in `system_state` under `worker:heartbeat:<name>` and surfaced in `/health/ready` and `/v1/storage/status`.
- Workers never delete local originals. Maintenance housekeeping expires abandoned uploads, prunes only bounded derived caches (thumbnails, remote-media cache), and reconciles interrupted work.

---

## 9. Compatibility and evolution

- v1 contract is `schema_version: "1.0"`. Additive fields may appear in responses; producers should ignore unknown response fields. Breaking changes require a new schema version or endpoint version.
- Producer SDK helper `LDHClient.ingest()` encapsulates the three calls (create → upload → complete) with retries; `Outbox` stores durable queue rows in a producer-owned SQLite file and drains them idempotently.
