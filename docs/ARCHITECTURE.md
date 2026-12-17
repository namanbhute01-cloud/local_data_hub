# Local Data Hub — Architecture and INGRAV Integration

**Document status:** Proposed architecture / implementation baseline  
**Repository:** `local-data-hub`  
**Short name:** LDH  
**Initial deployment target:** One Linux workstation or small on-premises computer  
**Initial consumer:** INGRAV  
**Design goal:** A reusable, local-first data and evidence service that other projects can connect to through a stable API.

---

## 1. Executive decision

Build **Local Data Hub (LDH) as a separate repository and independently running service**. Do not turn it into an INGRAV submodule, and do not make it depend on INGRAV's database schema.

LDH is a reusable data/evidence layer. It accepts files and their searchable metadata from applications, stores and indexes them locally, optionally mirrors them to cloud storage, and exposes them through an authenticated local web interface and API.

INGRAV remains responsible for its own business and computer-vision domain:

- camera configuration and frame acquisition;
- ROI processing, vehicle detection and camera-local tracking;
- detection/event records and their domain-specific state;
- INGRAV-specific CSV/report logic;
- any future ANPR, OCR, material verification or weighbridge workflow when those features are actually implemented.

LDH is responsible for reusable data/evidence services:

- receiving files and generic metadata from multiple applications;
- assigning a stable hub asset ID and recording provenance;
- storing the original bytes locally;
- calculating and verifying SHA-256 checksums;
- indexing/searching assets across source applications;
- optional Google Drive replication and recovery;
- authenticated image/file preview and download;
- thumbnail and remote-download caches;
- audit history, health checks and retention policies.

**Important separation:** LDH does not replace INGRAV's SQLite database, and it must not silently become the source of truth for vehicle detections. INGRAV owns detection facts; LDH owns the asset catalogue and storage-location state. The integration connects them through a versioned contract and an outbox worker.

## 2. What the uploaded research report establishes—and what needs refinement

The research report recommends a lightweight FastAPI backend, compiled React/Vite frontend, SQLite, a separate Drive worker, authenticated media routes and private Tailscale access. Those are sound building blocks for a local control service. It also correctly identifies that a general-purpose NVR or file manager does not automatically provide INGRAV's domain-specific evidence and reporting model.

For a **separate reusable repository**, refine that design in five ways:

1. **Give LDH its own database.** Do not make the hub read or migrate every consuming project's database directly. Each project owns its domain schema; LDH owns an asset catalogue.
2. **Use adapters and an outbox.** A consumer project publishes assets asynchronously through a stable API. Camera/inference code must never wait for a Drive request or a hub network call.
3. **Keep local storage as the default durable copy.** Drive should be a replica/backup by default. Do not delete the local original merely because an upload request succeeded. Optional local eviction belongs in a later, explicitly configured lifecycle feature.
4. **Separate file access from domain reporting.** LDH can catalogue CSV files and preview them. A live INGRAV detection-record explorer should query an INGRAV-owned read-only API/adapter, not pretend that an exported CSV is a live database.
5. **Do not assume a Drive OAuth scope can browse any existing folder.** The `drive.file` scope is intentionally limited to app-used files and/or files the user selects. Existing folders may require a Picker/selection flow or a different, carefully reviewed permission design.

The original research report states that automated inspection of the INGRAV and Vibe Alchemist repositories was blocked. Therefore, no current INGRAV schema, path, uploader implementation or exact module name is treated as verified in this document. Phase 0 below is mandatory before connecting anything.

## 3. Scope and non-goals

### 3.1 Initial release (v1)

- Single-owner installation, with a design that can later add more users/roles.
- Multiple registered source applications, each with its own API credential.
- Images, PDFs, CSVs, JSON files, logs and other ordinary file artifacts.
- Local-first object storage on the host's local disk.
- SQLite catalogue database in WAL mode, on the same host as all LDH processes.
- A background job worker for optional Google Drive replication.
- Web UI: overview, asset gallery, asset detail, source-app filter, file preview/download, sync status and health.
- REST API plus a small Python client/SDK for project integrations.
- Localhost access first; optional trusted LAN and Tailscale access later.
- Safe backup, idempotent ingestion, retry and recovery tests.

### 3.2 Explicitly out of scope for v1

- Replacing project databases or centralizing all project business records.
- Running YOLO, OCR, ANPR, re-identification or other inference inside LDH.
- Replacing an NVR or recording every frame from every camera.
- Public internet hosting or anonymous/public media links.
- Multi-tenant SaaS, complex enterprise RBAC, ERP integration or multi-site replication.
- Automatic deletion of the only local copy immediately after cloud upload.
- Direct access to arbitrary filesystem paths supplied by a browser or source application.

## 4. System context

```mermaid
flowchart LR
    subgraph APPS[Producer applications]
      I[INGRAV]
      F[Future project A]
      P[Future project B]
    end
    subgraph HUB[Local Data Hub - separate process/repository]
      API[FastAPI API]
      DB[(LDH SQLite catalogue)]
      STORE[(Local object store)]
      WORKER[Background jobs / Drive worker]
      UI[React web UI]
      CACHE[(Thumbnail and remote cache)]
    end
    DRIVE[(Google Drive replica - optional)]
    BROWSER[Owner browser / phone]
    I -->|INGRAV adapter + outbox| API
    F -->|SDK / REST contract| API
    P -->|SDK / REST contract| API
    API --> DB
    API --> STORE
    API --> CACHE
    WORKER --> DB
    WORKER --> STORE
    WORKER <-->|Drive API| DRIVE
    UI <-->|Authenticated HTTPS / REST| API
    BROWSER --> UI
```

The detector, hub API and hub worker are independent operating-system processes. A temporary hub/API outage must increase an ingestion backlog, not stop camera capture or detection.

## 5. Process and responsibility boundaries

| Process | Responsibility | Must not do |
|---|---|---|
| Producer application (e.g. INGRAV) | Generate domain records and evidence; write a durable outbox entry | Wait for cloud upload; call Drive in its inference loop |
| Producer adapter/worker | Read the producer outbox, send metadata and bytes to LDH, retry safely | Modify LDH's database directly |
| LDH API | Authenticate requests, validate manifests, store incoming files, serve catalogue and media endpoints | Run computer vision or expose raw filesystem paths |
| LDH job worker | Drive upload, remote verification, retry, thumbnail generation and maintenance jobs | Delete local originals unless an explicit retention/eviction policy is enabled |
| LDH UI | Search and browse authorized assets, previews, exports and health | Hold Drive OAuth tokens or access arbitrary local paths |
| Google Drive provider | Replicate and retrieve bytes using server-side credentials | Share archived evidence publicly by default |

Initially the API and job worker can share one codebase and one SQLite database, but they should run as separate commands/services. Keep worker concurrency configurable; start with one Drive upload worker.

## 6. Recommended technology stack

| Layer | Initial choice | Reason |
|---|---|---|
| Backend/API | Python 3.11+ and FastAPI | Matches the Python producer ecosystem; typed request validation and straightforward file streaming |
| ASGI server | Uvicorn | Simple local service process |
| Catalogue | SQLite, WAL mode | Lightweight local database; supports concurrent readers with a writer on one host |
| Filesystem object store | Local directories addressed by SHA-256 | Durable, inspectable and independent from source project folders |
| Job execution | SQLite-backed job table + worker process | No Redis/Celery requirement for a single-host v1 |
| Frontend | React + TypeScript + Vite | Rich gallery/filter UI; compiled static assets served by FastAPI |
| Image processing | Pillow | Thumbnail generation and basic image metadata |
| Drive | Google Drive API v3 | Optional cloud replica and remote retrieval |
| UI authentication | Local owner account; Argon2id password hashing; opaque server-side sessions | Works when internet/Google is unavailable |
| App authentication | Per-source API keys, stored hashed by LDH | Separates INGRAV credentials from UI login |
| Remote private access | Tailscale Serve | Private tailnet access without public port forwarding |
| Service supervision | systemd on Linux | Restart policies, logs and boot-time startup |

Do not introduce PostgreSQL, Redis, Docker, Kubernetes, Next.js or a separate cloud backend in v1 unless measurements show a concrete need. Node.js is needed to build the frontend, not to serve the compiled production frontend.

## 7. Detailed component architecture

### 7.1 Producer adapter contract

Each project implements a small adapter. The adapter translates that project's record and file into a generic LDH asset manifest. The hub must not contain `if source_app == "ingrav"` logic throughout the storage code.

Adapter responsibilities:

- create stable source asset IDs;
- map source-specific metadata to generic fields and metadata JSON;
- read files from approved source locations;
- enqueue submissions durably (outbox preferred);
- retry requests using the same idempotency key;
- store the returned `hub_asset_id` in the producer's own record;
- expose a link back to the source application's record where available.

### 7.2 Ingestion workflow

Use a two-stage upload protocol so large files and interrupted transfers can be handled safely.

1. Producer posts a manifest to `POST /v1/ingestions` with its API key and idempotency key.
2. LDH validates the source application, schema version, filename, MIME type, declared size, checksum and metadata limits. It returns an `upload_id` and `asset_id`.
3. Producer streams bytes to `PUT /v1/ingestions/{upload_id}/content`.
4. LDH writes to a random staging filename under `staging/`, calculates SHA-256 while receiving, and checks actual size and checksum against the manifest.
5. LDH fsyncs/flushes as appropriate, then atomically moves the completed object into the content-addressed store.
6. LDH marks the asset `LOCAL_READY` and returns the stable `asset_id`.
7. A separate job worker may move the asset's remote replica state to `PENDING`, `UPLOADING`, and `VERIFIED`.
8. Producer marks its outbox item delivered and stores `hub_asset_id` only after receiving the successful completion response.

The API must be idempotent. A retry with the same `(source_app, source_asset_id)` must return the same hub asset, not create another copy. If the same idempotency key is reused with a different checksum/size, return a conflict and log it.

### 7.3 Generic asset manifest

Example request (illustrative contract, not an assertion about the current INGRAV schema):

```json
{
  "schema_version": "1.0",
  "source_app": "ingrav",
  "source_asset_id": "evt-20261217-000123-evidence",
  "source_record_id": "123",
  "asset_type": "vehicle_evidence_image",
  "filename": "vehicle-evidence.jpg",
  "mime_type": "image/jpeg",
  "size_bytes": 482910,
  "sha256": "<64-character-lowercase-sha256>",
  "created_at": "2026-12-17T08:05:12Z",
  "tags": ["vehicle", "truck", "gate"],
  "metadata": {
    "camera_id": "CAM01",
    "vehicle_class": "truck",
    "confidence": 0.93,
    "camera_local_track_id": "CAM01-TRK-123"
  },
  "source_url": "http://127.0.0.1:8000/detections/123"
}
```

Rules:

- `source_app` and `source_asset_id` form the producer-side idempotency identity.
- `asset_id` is generated by LDH and is the canonical hub reference.
- `source_record_id` is an opaque string; do not assume it is an integer.
- `metadata` is JSON with size/depth limits. It is descriptive, not executable.
- `filename` is display metadata only; it is never used as a filesystem path.
- All timestamps are ISO 8601 UTC.
- Do not add `global_vehicle_id`, plate text, material identity or verification claims unless the source application has actually measured/verified those fields.

### 7.4 Storage model

**Default policy: local-first, cloud-replicated.** The hub's local object store remains the durable local copy. Google Drive is a second location, not a replacement for the local catalogue.

Recommended directories (configurable; keep outside the Git repository):

```text
$LDH_DATA_DIR/
  ldh.sqlite3
  objects/
    sha256/
      ab/
        abcdef...       # key derived from the full SHA-256
  staging/
  cache/
    thumbnails/
    remote-media/
  exports/
  logs/
  backups/
```

- Never put the database or object store on an SMB/NFS/network-mounted directory for the initial SQLite deployment.
- Never use a client-supplied filename to construct the object path.
- Use a random staging filename, verify the bytes, then atomically rename to the hash-derived object path.
- Preserve original file bytes. Generate thumbnails/previews as derivatives, not replacements.
- A future deduplication layer can let several asset rows reference one object row with the same SHA-256.
- Keep application data, OAuth tokens and secrets outside the source repository; set restrictive filesystem permissions.

### 7.5 Availability and lifecycle state

Do not compress local and remote availability into one ambiguous status string. Store locations independently.

For each asset, the API should return something like:

```json
{
  "asset_id": "ldh_...",
  "availability": {
    "local": true,
    "google_drive": true
  },
  "integrity": {
    "local_verified_at": "2026-12-17T08:05:15Z",
    "remote_verified_at": "2026-12-17T08:06:02Z",
    "sha256": "<sha256>"
  }
}
```

Suggested location states:

- Local: `RECEIVING`, `READY`, `MISSING`, `CORRUPT`.
- Remote: `NOT_CONFIGURED`, `PENDING`, `UPLOADING`, `VERIFIED`, `RETRY_WAIT`, `FAILED`, `MISSING`, `CORRUPT`.

Suggested asset-level summary states: `LOCAL_ONLY`, `LOCAL_AND_REMOTE`, `REMOTE_ONLY`, `ATTENTION_REQUIRED`.

**No automatic local deletion in v1.** If disk pressure later requires eviction, implement it as a distinct policy that requires remote verification, age/retention criteria, an operator-configured limit, audit logs and a tested restore path. Do not make “upload succeeded” equivalent to “safe to delete.”

### 7.6 Google Drive provider

Implement Drive behind a storage-provider interface, not inside the API routes or producer adapters.

Provider interface (conceptual):

```python
class StorageProvider(Protocol):
    def put(self, local_path: Path, *, object_key: str, mime_type: str) -> RemoteObject: ...
    def stat(self, remote_id: str) -> RemoteObjectMetadata: ...
    def open(self, remote_id: str) -> BinaryIO: ...
    def delete(self, remote_id: str) -> None: ...  # disabled for v1 lifecycle jobs
```

Google Drive-specific rules:

- Use OAuth 2.0 user credentials for a personal Google Drive, unless the deployment is deliberately using a Workspace Shared Drive and its administrator has configured service-account access.
- Prefer the least-privilege `drive.file` scope for files created/managed by the app. It does **not** grant unrestricted access to all existing Drive files. For an existing user-selected folder/file, use a suitable Picker/selection flow or evaluate the required broader scope and its verification implications before implementation.
- Store refresh tokens and OAuth client secrets outside the repository with owner-only permissions.
- Create a private app-managed root folder and store its Drive folder ID in configuration/database. Store remote `file_id` values per asset; do not reconstruct remote identity from names or folder paths.
- Use resumable uploads for large/interruption-prone files. For small images, a simple/multipart upload may be sufficient; choose by file size and retry behavior.
- After upload, fetch metadata including `id`, `size`, `mimeType`, `md5Checksum` (where provided) and `parents`. Compare the remote size and MD5 against the local bytes. The local SHA-256 remains the canonical content identity. If a provider response cannot supply a comparable checksum, download and verify the remote bytes before declaring full integrity.
- Retry transient network errors, 429 and selected 5xx responses with exponential backoff and jitter. Treat permission failures and invalid credentials as actionable configuration errors, not infinite fast retries.
- Do not store access tokens, OAuth URLs or public Drive links in browser JavaScript. The browser asks LDH for an authorized asset; LDH resolves the stored `file_id` server-side.
- Do not make evidence folders public by default.

The user must choose the Drive account/root-folder strategy before Phase 4. A service account is not automatically the right option for an individual's personal Drive; files created by a service account are owned by that account unless the Workspace arrangement is configured otherwise.

### 7.7 Unified media retrieval

All UI and API media requests use `asset_id`, never a path or Drive URL.

Resolution order:

1. Local object store (normal path).
2. Local remote-media cache (if local copy has been intentionally evicted or restored from Drive recently).
3. Configured remote provider using the stored remote ID; download into a temporary file, verify integrity, atomically add to cache, then serve.
4. Return a typed `404`/`502`/`503` response when the object is missing or upstream storage is unavailable. Do not silently return a broken image or fabricate a success response.

Use authenticated `FileResponse` or streaming responses. Add `Content-Disposition: attachment` only for downloads; use safe content types and `X-Content-Type-Options: nosniff`. Do not expose local paths in API payloads.

### 7.8 Catalogue database

LDH owns `ldh.sqlite3`. It is not the INGRAV database.

Suggested v1 tables:

| Table | Purpose |
|---|---|
| `source_apps` | Registered producer applications and status |
| `api_credentials` | Hashed integration keys, scopes, created/revoked timestamps |
| `users` | Local owner account and password hash |
| `sessions` | Opaque session token hashes, expiry and revocation |
| `assets` | Stable hub asset ID, source identity, type, filename, MIME type, checksum, size, dates and metadata JSON |
| `asset_locations` | Local/Drive location, locator, state, checksum, size and verification timestamps |
| `jobs` | Durable background job queue, attempts, next retry time, lease and last error |
| `audit_events` | Login, access, export, credential and lifecycle audit trail |
| `schema_migrations` | Ordered/idempotent hub database migrations |

Recommended uniqueness/index rules:

- Unique `(source_app_id, source_asset_id)` for idempotent ingestion.
- Unique `assets.asset_id`.
- Index `(source_app_id, created_at DESC)`, `(asset_type, created_at DESC)`, and remote-state/next-retry fields used by the worker.
- Avoid storing arbitrary full filesystem paths in public-facing rows. A local object key should be derived or validated by the storage service.
- Use parameterized SQL only.

Connection pragmas should be set on each connection as appropriate: `journal_mode=WAL`, `busy_timeout` (for example 5000–10000 ms), `foreign_keys=ON`, and a deliberate `synchronous` setting. Keep transactions short. WAL improves local read/write concurrency, but SQLite still serializes writers and WAL requires processes to share the same host; it is not suitable for a network filesystem deployment.

### 7.9 Frontend pages

Build a functional interface in this order:

1. **Overview:** total assets, source applications, local storage usage, Drive backlog, latest ingestions and health.
2. **Assets:** lazy-loaded thumbnails/list, search, filter by source app/type/date/tags/availability, pagination.
3. **Asset detail:** preview, original filename, checksum, size, source application, source record ID, timestamps, metadata, and local/remote availability.
4. **Source applications:** registered apps, last ingestion, credential status and enable/disable controls.
5. **Storage:** local object-store usage, Drive queue, failed jobs, retry action and remote folder status.
6. **Exports:** browse/download stored CSV/JSON artifacts. Do not label a CSV snapshot as a live query of the source project's database.
7. **System health:** API/worker heartbeats, database health, disk space, cache size, last successful backup and recent errors.

Use responsive layout, server-side pagination and `loading="lazy"` for media. The first usable version can use a modest component library; avoid building a complex analytics dashboard before ingestion, integrity and authorization work reliably.

### 7.10 REST API surface

All routes except a minimal liveness endpoint and login require authentication. Integration ingestion routes require a source-app API key.

| Method and path | Auth | Purpose |
|---|---|---|
| `GET /health/live` | None; minimal | Process liveness only |
| `GET /health/ready` | Local/admin | DB, object-store and worker readiness |
| `POST /v1/auth/login` | Public + rate limit | Establish owner session |
| `POST /v1/auth/logout` | Owner + CSRF | Revoke current session |
| `POST /v1/ingestions` | Source API key | Validate manifest; create or return idempotent upload |
| `PUT /v1/ingestions/{upload_id}/content` | Same source API key | Stream file bytes into staging |
| `POST /v1/ingestions/{upload_id}/complete` | Same source API key | Verify and finalize the object |
| `GET /v1/assets` | Owner | Search/paginate catalogue |
| `GET /v1/assets/{asset_id}` | Owner | Read asset metadata |
| `GET /v1/assets/{asset_id}/content` | Owner | Preview/stream original bytes |
| `GET /v1/assets/{asset_id}/thumbnail` | Owner | Serve cached/generated thumbnail |
| `GET /v1/jobs` | Owner | Inspect job queue |
| `POST /v1/jobs/{job_id}/retry` | Owner + CSRF | Requeue a retryable job |
| `GET /v1/sources` | Owner | List registered source apps |
| `GET /v1/storage/status` | Owner | Local/remote storage summary |

Use page/limit pagination with server-enforced maximums, strict validation of IDs and filters, and stable sorting. Return structured errors with a machine-readable code and `retryable` boolean. Never accept `path`, `local_path`, `drive_url` or arbitrary SQL from clients.

### 7.11 API key and UI authentication

Use two separate security domains:

**Project integration:**
- Generate a random high-entropy API key per source application.
- Show the raw key once; store only a cryptographic hash in LDH.
- Restrict the key to ingestion operations for its registered `source_app`.
- Support revocation and rotation without changing the owner login.
- Put the key in an environment file or secret file readable only by the producer service account.

**Owner web login:**
- Hash passwords with Argon2id (for example via `pwdlib[argon2]`).
- Use opaque random session tokens; store only token hashes in the sessions table.
- Set cookies `HttpOnly`, `SameSite=Lax`, and `Secure` when accessed over HTTPS.
- Protect state-changing cookie-authenticated requests with CSRF tokens.
- Rate-limit login attempts and record failures.
- Create the initial owner through a CLI bootstrap command; never ship a default password.

Also enforce filesystem permissions, safe content types, path containment, request-size limits, and audit logging. Authentication must remain enabled on LAN and tailnet access; a private network is not a replacement for application authorization.

## 8. INGRAV connection architecture

### 8.1 Target topology

```mermaid
flowchart TB
    subgraph ING[INGRAV repository]
      DET[Existing detector / tracker]
      DB[(INGRAV SQLite DB)]
      OUT[New transactional outbox table]
      AD[New ldh_client adapter + sync worker]
      DET --> DB
      DET --> OUT
      OUT --> AD
    end
    subgraph LDH[Separate local-data-hub repository]
      API[LDH FastAPI ingestion API]
      CDB[(LDH SQLite catalogue)]
      OBJ[(LDH local object store)]
      JOB[LDH Drive sync worker]
      API --> CDB
      API --> OBJ
      CDB --> JOB
      OBJ --> JOB
    end
    AD -->|HTTPS/localhost API + API key| API
    JOB <-->|Optional Drive API| DRIVE[(Google Drive)]
```

For one laptop, LDH can listen on `127.0.0.1:8787` and INGRAV can submit over loopback. They still remain separate processes and repositories. If they later run on separate machines, use TLS/private networking and a supported client credential; do not share the SQLite database file between hosts.

### 8.2 Phase 0: inspect INGRAV before modifying it

Run a read-only audit of the **actual local clone**. Do not apply proposed columns or assume names from this document.

1. Record the current Git branch and working-tree status. Make a backup/branch before any edits.
2. Find the configured SQLite database path from the actual configuration and runtime code.
3. Inspect the real schema using `sqlite3 <actual-db-path> '.schema'` and `PRAGMA table_info(<actual-table>)`.
4. Trace the exact function that saves an evidence image and identify whether file creation and detection-row insertion happen in one logical operation.
5. Inspect the actual CSV generation path and fields.
6. Find all Google Drive code, OAuth token locations, uploader processes, cleanup code and delete conditions.
7. Record existing stable detection IDs, filenames, relative paths, image MIME types and whether hashes are currently available.
8. Identify where the real-time loop ends and whether a worker queue/outbox already exists.
9. Write the results into `docs/INGRAV_INTEGRATION_AUDIT.md` before changing code.

**Do not use the hub to work around a broken existing Drive integration before understanding it.** First establish which component currently uploads, which component deletes local files, and whether any existing remote files are referenced by stable Drive IDs.

### 8.3 Minimal INGRAV changes

After the audit, add only the integration pieces required:

- a stable `source_asset_id` for every image selected for publication;
- an `ldh_outbox` table in the INGRAV database (or adapt a proven existing outbox);
- one outbox row written in the same SQLite transaction as the detection/evidence record whenever possible;
- fields for `source_asset_id`, `source_record_id`, `local_rel_path`, `sha256`, `size_bytes`, `state`, `attempts`, `next_attempt_at`, `last_error`, `hub_asset_id`, `created_at`, `published_at`;
- an `ingrav_ldh_worker` process that reads the outbox and posts to LDH;
- optional `hub_asset_id` on the detection record if useful, added through a safe additive migration;
- a settings block for LDH URL, API key path, selected evidence classes and retry policy.

If the current detector's database write path cannot safely support an outbox transaction in the first integration pass, use a read-only polling adapter with a durable cursor and explicitly document the small crash window. Do not make HTTP requests from the camera/inference thread.

### 8.4 What the INGRAV adapter sends

For each selected evidence image, send:

- source app: `ingrav`;
- stable source asset ID: derived from a stable event/detection ID, not just a filename;
- source record ID: the actual INGRAV primary key/identifier after it has been inspected;
- asset type: for example `vehicle_evidence_image`;
- filename/MIME type/byte size/SHA-256;
- camera ID, vehicle class, confidence, camera-local track ID and captured timestamp when those fields actually exist;
- a local application link/route if one exists.

Do not claim that a track ID identifies the same vehicle across cameras. Do not send cargo/material/plate fields as verified facts unless the INGRAV feature has implemented and validated them.

### 8.5 Delivery and failure behavior

- The outbox worker reads a bounded batch and marks items as leased/in progress with a lease timeout.
- It sends the manifest and file using the LDH API.
- It retries network errors, 429 and 5xx with exponential backoff and jitter.
- It treats authentication/validation/conflict errors as actionable and surfaces them in logs/dashboard.
- It marks the outbox item delivered only after LDH returns successful finalization and a stable `asset_id`.
- If LDH is offline, INGRAV continues normally and the outbox grows on local disk.
- A startup recovery routine resets expired leases to retryable state.
- The producer keeps its own source file until successful hub receipt. After that, it still does not delete the file unless a separately configured INGRAV retention policy says so.

### 8.6 Existing Google Drive data and uploader migration

Do not run the old INGRAV uploader and the new LDH Drive worker against the same new evidence set at the same time. That creates duplicate uploads and ambiguous ownership.

Use a staged cutover:

1. Keep the current Drive integration unchanged while Phase 0 documents its real behavior.
2. Start LDH with local-only storage and ingest a small test set. Do not delete source files.
3. Add a separate test Drive folder and verify upload, remote metadata, download and checksum behavior.
4. Choose one component as the sole uploader for new assets. Recommended final owner: LDH's Drive provider.
5. Disable the legacy uploader for new items only after the new path passes validation.
6. Import/index legacy Drive items only when their stable Drive IDs and source associations can be mapped. Do not rely on duplicate filenames.
7. Keep legacy remote data intact until reconciliation and restore tests pass.

### 8.7 Live INGRAV records and CSV explorer

There are two different kinds of data:

- **Asset catalogue:** images, videos, CSV exports, PDFs and files. LDH owns this index.
- **Live detection records:** structured INGRAV events and operational fields. INGRAV owns this data.

For an INGRAV-specific live table in the hub UI, add an optional INGRAV plugin page that calls a read-only INGRAV API or a carefully scoped local read-only repository adapter. Do not point the generic LDH core at arbitrary SQLite files and do not merge INGRAV tables into `ldh.sqlite3`.

## 9. Repository layout

```text
local-data-hub/
  README.md
  ARCHITECTURE.md
  VALIDATION.md
  pyproject.toml
  .env.example
  .gitignore
  backend/
    ldh/
      __init__.py
      main.py
      config.py
      logging_config.py
      db/
        connection.py
        migrations/
      models/
      api/
        auth.py
        ingestions.py
        assets.py
        jobs.py
        sources.py
        health.py
      services/
        ingestion.py
        object_store.py
        asset_catalogue.py
        thumbnail_service.py
        security.py
        audit.py
      providers/
        base.py
        local.py
        google_drive.py
      workers/
        drive_sync.py
        maintenance.py
      cli.py
    tests/
      unit/
      integration/
      security/
      fixtures/
  frontend/
    package.json
    vite.config.ts
    src/
      app/
      pages/
      components/
      api/
      types/
  scripts/
    dev.sh
    backup.sh
  deploy/
    systemd/
      ldh-api.service
      ldh-worker.service
  docs/
    API_CONTRACT.md
    INGRAV_INTEGRATION_AUDIT.md
```

The exact folder names can evolve. Keep domain logic, providers, API routes and UI separated; do not create dozens of abstractions before the first working ingestion path exists.

## 10. Build roadmap

### Phase 0 — Audit and specification

- Audit INGRAV and its current Drive integration locally.
- Record schema, evidence lifecycle, source paths and CSV behavior.
- Confirm target host storage location and available disk space.
- Decide the initial Drive account and root-folder model.
- Freeze the generic asset manifest/API contract.

**Exit condition:** no unverified assumptions remain about the first INGRAV adapter; the hub contract is documented.

### Phase 1 — Hub skeleton and local object store

- Create the separate `local-data-hub` repository.
- Add configuration, logging, SQLite migrations and health endpoints.
- Implement source-app registration and API-key bootstrap.
- Implement two-stage ingestion and hash verification.
- Implement local asset listing and authorized content retrieval.

**Exit condition:** a test producer can submit an image twice with the same idempotency key and get one asset; local bytes match SHA-256.

### Phase 2 — Durable jobs and recovery

- Add job table, leases, retries and startup recovery.
- Add thumbnail generation and bounded cache.
- Add backup/restore scripts for both catalogue and object store.
- Test disk-full, process-kill and interrupted-upload scenarios.

**Exit condition:** no partial upload becomes visible as a complete asset; recovery is deterministic.

### Phase 3 — UI and owner security

- Add Argon2id owner bootstrap and session cookies.
- Add CSRF protection, audit events and authorization tests.
- Build Overview, Assets and Asset Detail first.
- Add Sources, Jobs, Storage and Health pages.

**Exit condition:** unauthorized clients cannot view or download any asset; authenticated local browser can search and retrieve assets.

### Phase 4 — Google Drive provider

- Configure OAuth/API access and an app-managed root folder.
- Implement serialized/resumable upload, metadata verification and download.
- Store Drive file IDs and remote checksums.
- Do not enable local deletion.

**Exit condition:** test files can be uploaded, fetched and reverified after clearing the local test cache; outage/retry tests pass.

### Phase 5 — INGRAV adapter

- Add the INGRAV outbox/adapter based on the Phase 0 audit.
- Start with a small sample class or explicit test mode.
- Verify source record ↔ hub asset mapping.
- Test LDH outage while INGRAV continues capturing.

**Exit condition:** INGRAV records reference their hub assets; queue drains without blocking detection; checksums match.

### Phase 6 — Controlled migration and operational deployment

- Select one uploader as owner for all new assets.
- Reconcile legacy Drive assets where stable IDs exist.
- Add systemd units and resource limits based on measurements.
- Configure localhost, then trusted LAN/Tailscale access.
- Document daily backup, restore and token-rotation procedures.

**Exit condition:** full validation checklist passes and a restore drill is completed.

## 11. Local development and deployment sequence

These are setup commands for a new repository. Review package versions and lock dependencies when implementation begins.

```bash
mkdir -p ~/Projects/local-data-hub
cd ~/Projects/local-data-hub
git init

python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install fastapi 'uvicorn[standard]' pydantic-settings python-multipart \
  'pwdlib[argon2]' pillow httpx google-api-python-client \
  google-auth google-auth-oauthlib google-auth-httplib2 pytest
```

Create an external data directory (adjust disk/path to your system):

```bash
mkdir -p "$HOME/.local/share/local-data-hub"/{objects/sha256,staging,cache/thumbnails,cache/remote-media,exports,logs,backups}
chmod 700 "$HOME/.local/share/local-data-hub"
```

During early development, bind the API to loopback only:

```bash
uvicorn ldh.main:app --host 127.0.0.1 --port 8787 --reload
```

Build the frontend in development, then serve its compiled `dist/` output through the backend or a local reverse proxy. Do not run the Vite dev server as the production service.

For a private tailnet endpoint after the local service is secured and tested, use the current Tailscale Serve CLI flow, for example:

```bash
sudo tailscale serve --bg 8787
tailscale serve status
```

Confirm the resulting hostname, HTTPS configuration and tailnet access policy in Tailscale before using it. Do not use Tailscale Funnel for this private evidence service. Keep authentication enabled even behind Tailscale.

## 12. Configuration example

`.env.example` (place real secrets in a protected environment file or secret store):

```dotenv
LDH_ENV=development
LDH_HOST=127.0.0.1
LDH_PORT=8787
LDH_DATA_DIR=/home/USER/.local/share/local-data-hub
LDH_DATABASE_PATH=/home/USER/.local/share/local-data-hub/ldh.sqlite3
LDH_MAX_UPLOAD_BYTES=1073741824
LDH_THUMBNAIL_CACHE_BYTES=1073741824
LDH_REMOTE_CACHE_BYTES=2147483648
LDH_DRIVE_ENABLED=false
LDH_DRIVE_ROOT_FOLDER_ID=
LDH_SESSION_COOKIE_SECURE=false
LDH_LOG_LEVEL=INFO
```

Do not commit `.env`, OAuth token JSON, client secrets, service-account keys, SQLite files, local evidence, cache files or generated exports.

## 13. Operational principles

1. **Local-first:** local evidence remains available when the internet or Google Drive is down.
2. **Non-blocking producers:** producer workers submit asynchronously; inference/capture never waits for the hub or cloud.
3. **One owner per responsibility:** source app owns domain records; hub owns asset catalogue; provider owns remote transport.
4. **Verify before state transition:** do not call a remote copy `VERIFIED` until the stored ID, byte size and checksum/integrity check have been validated.
5. **No silent deletion:** local eviction is explicit, audited and tested separately.
6. **Idempotent delivery:** retries cannot create duplicate logical assets.
7. **No path trust:** IDs resolve through the catalogue; clients never provide filesystem paths.
8. **Private by default:** localhost first, then controlled LAN/Tailscale; no public media URLs.
9. **Observable failures:** every worker/job has attempts, last error, next retry and a visible state.
10. **Measure before optimizing:** establish detector performance before and after the hub is enabled.

## 14. Reference documentation

- Google Drive API scopes: <https://developers.google.com/workspace/drive/api/guides/api-specific-auth>
- Google Drive OAuth scopes: <https://developers.google.com/identity/protocols/oauth2/scopes>
- Google Drive upload types: <https://developers.google.com/workspace/drive/api/guides/manage-uploads>
- Google Drive download and `alt=media`: <https://developers.google.com/workspace/drive/api/guides/manage-downloads>
- Google Drive file metadata: <https://developers.google.com/workspace/drive/api/guides/file-metadata>
- SQLite WAL: <https://sqlite.org/wal.html>
- FastAPI static files: <https://fastapi.tiangolo.com/tutorial/static-files/>
- Tailscale Serve: <https://tailscale.com/docs/features/tailscale-serve>
- Tailscale Serve CLI: <https://tailscale.com/docs/reference/tailscale-cli/serve>

---

## 15. Final architecture recommendation

Build `local-data-hub` as a **local-first, API-driven asset and evidence service** with its own SQLite catalogue, content-addressed local object store, FastAPI backend, compiled React frontend and independent background worker. Connect INGRAV through a small outbox-driven adapter. Add Google Drive as an optional replica provider only after local ingestion, integrity, recovery and access control are proven.

This gives INGRAV the unified evidence browser it needs now while allowing future projects to reuse the same ingestion, storage, search, preview, archive and access layer without adopting INGRAV's internal database or computer-vision code.
