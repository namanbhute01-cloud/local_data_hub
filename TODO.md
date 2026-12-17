# Local Data Hub — Build TODO

Status legend: `[x]` done & verified by automated tests, `[~]` implemented but requires external credentials/repository to verify, `[ ]` not started.

## Phase 0 — Audit and specification
- [x] Read and critically review ARCHITECTURE and VALIDATION documents (`docs/CRITICAL_REVIEW.md`)
- [x] Freeze the generic asset manifest and REST contract (`docs/API_CONTRACT.md`)
- [x] Create repository skeleton, `.gitignore`, `.env.example`, `pyproject.toml`
- [x] Read-only audit of local INGRAV clone at `/home/naman/automated_tracker` (`docs/INGRAV_INTEGRATION_AUDIT.md`)
- [ ] Confirm production host storage location, disk budget and Drive account/root-folder strategy (operator decision)

## Phase 1 — Hub skeleton and local object store
- [x] Config (pydantic-settings), logging (rotating, secret-free), app factory
- [x] SQLite migrations (WAL, busy_timeout, foreign_keys, synchronous=NORMAL)
- [x] Health endpoints (`/health/live`, `/health/ready`)
- [x] Source-app registration, API-key generation/revocation (hashed keys), CLI bootstrap
- [x] Content-addressed local object store (sha256 paths, random staging, atomic move, containment checks)
- [x] Two-stage ingestion: manifest -> staged streaming upload -> hash/size verification -> atomic finalize
- [x] Idempotent `(source_app, source_asset_id)` handling, conflict on checksum/size change, concurrent duplicate safety
- [x] Local asset listing/filtering/pagination, detail, authorized content download
- [x] Structured errors with machine-readable `code` and `retryable`
- [x] Tests ING-001..ING-015 (incl. streaming, unsafe filenames, metadata limits, MIME safety)

## Phase 2 — Durable jobs and recovery
- [x] SQLite job queue: enqueue, atomic lease claim, retry with exponential backoff + jitter, max attempts, fail states
- [x] Startup/periodic lease recovery and reconciliation of interrupted uploads (including crash around atomic rename)
- [x] Thumbnail generation (Pillow, EXIF-safe, atomic cache write) + bounded cache pruning
- [x] Backup (SQLite online backup API + objects + manifest with SHA-256) and restore tooling
- [x] Integrity verification (`verify-all`, per-asset verify endpoint, missing/corrupt state transitions)
- [x] Maintenance worker (stale upload expiry, cache pruning, lease recovery, heartbeat)
- [x] Recovery tests: partial upload, corrupt object, missing object, crash-before/after rename, ENOSPC path, backup/restore

## Phase 3 — Owner security, APIs and UI
- [x] Argon2id owner bootstrap via CLI (no default password)
- [x] Opaque server-side sessions (hashed tokens), HttpOnly/SameSite/Secure cookies, expiry & revocation
- [x] CSRF tokens for state-changing cookie-authenticated requests
- [x] Login rate limiting/cooldown with audit events
- [x] Audit trail + audit query API
- [x] Sources API, Jobs API (retry), Storage status API, Overview API
- [x] Security tests SEC-001..SEC-017 applicable subset
- [x] React + TypeScript + Vite UI: Login, Overview, Assets, Asset detail, Sources, Storage/Jobs, Exports, Health, Audit
- [x] Compiled frontend served by FastAPI with SPA fallback

## Phase 4 — Google Drive provider (optional replica)
- [x] `StorageProvider` protocol, factory, typed errors
- [x] Fake Drive provider for deterministic tests
- [x] Google Drive provider: OAuth token loading, private root folder, (resumable) upload, metadata verification (size + MD5, download+SHA-256 fallback), download, stat, no public sharing, v1 delete disabled
- [x] Drive sync worker: `PENDING -> UPLOADING -> VERIFIED`, `RETRY_WAIT`, non-retryable auth failures, startup lease recovery
- [x] Remote retrieval fallback through authenticated media route with SHA-256 verification + cache
- [x] `ldh drive-auth` OAuth bootstrap command and remote verify command
- [x] Provider/worker tests with fake provider (upload, retry, auth fail, remote missing, remote-only retrieval, local never deleted)
- [ ] Live Google Drive test-folder validation (DRV-001..017) — requires operator OAuth credentials

## Phase 5 — Producer SDK and INGRAV adapter
- [x] Stdlib-only Python SDK (`sdk/ldh_client`) with streaming upload, idempotent retries/backoff, downloads
- [x] Generic durable outbox helper (`sdk/ldh_client/outbox.py`) usable by any producer
- [x] Reference producer demo (`examples/producer_demo.py`)
- [x] End-to-end real-HTTP test: multiple producers, LDH offline -> outbox backlog -> LDH restart -> idempotent drain
- [x] INGRAV audit documented from actual local clone (read-only); exact schema/evidence flow/Drive findings recorded
- [ ] INGRAV-side changes (`ldh_outbox` table, `ingrav_ldh_worker`, settings) — must be applied inside the INGRAV repo after audit review
- [ ] Live INGRAV isolation/performance measurement (ISO-001..008) on target hardware

## Phase 6 — Controlled migration and operational deployment
- [x] systemd unit files (`ldh-api.service`, `ldh-maintenance-worker.service`, `ldh-drive-worker.service`, `ldh-backup.service` + `ldh-backup.timer`) with hardening
- [x] `scripts/dev.sh`, `scripts/backup.sh`, `scripts/restore.sh` (executable)
- [x] Operations documentation: start/stop, backup/restore, key/token rotation, Tailscale Serve (no Funnel), cutover plan
- [x] Validation status matrix mapping VALIDATION IDs to automated tests vs manual/pending
- [ ] Full test suite + frontend production build + live server smoke test (expect 117+ passing, ~95s)
- [ ] Full restore drill on target host and legacy Drive uploader cutover (operator-run)

## Known deliberate decisions (see `docs/CRITICAL_REVIEW.md`)
- `PUT content` verifies and finalizes atomically; `POST complete` is an idempotent confirmation/status call.
- Zero-byte artifacts are accepted; `source_app` in manifest defaults to the API key's registered app.
- Local deletion is not implemented anywhere in v1; object store is deduplicated by SHA-256.
- Uploads that never complete expire after `LDH_UPLOAD_EXPIRY_HOURS` and their placeholder asset rows are removed.
