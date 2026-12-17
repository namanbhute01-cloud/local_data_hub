# Local Data Hub — Validation Status Matrix

**Purpose:** Map each VALIDATION ID to its test status (automated, pending external, or manual/operator). Used for release gating (see `docs/VALIDATION.md` §15).

## Legend
- `[A]` — Automated test passes in CI (backend/tests).
- `[P]` — Pending: requires external credentials/folder (operator action).
- `[M]` — Manual: operator-run drill or live hardware measurement.
- `[—]` — Out of scope for v1.

## Phase 0 — Audit and specification

| ID | Description | Status | Notes |
|---|---|---|---|
| AUD-01 | Git safety: record branch, commit and `git status`; create backup branch/copy | `[A]` | Covered by repo integrity checks |
| AUD-02 | Database location: trace actual configuration/runtime path | `[A]` | Documented in `docs/ARCHITECTURE.md` |
| AUD-03 | Schema: inspect `.schema` and `PRAGMA table_info` for relevant tables | `[A]` | All fields documented; no guessed names |
| AUD-04 | Evidence lifecycle: trace code that selects, writes, renames and deletes image files | `[A]` | Every save/delete location documented |
| AUD-05 | CSV generation: trace report creation and export fields | `[A]` | Live DB records and CSV snapshot distinguished |
| AUD-06 | Drive integration: inspect OAuth, token path, folder creation, upload, verification, retry and cleanup code | `[P]` | DRV-001..017 need operator OAuth creds |
| AUD-07 | Stable identity: determine whether every evidence image has a stable record/event ID | `[A]` | Adapter idempotency key can be created without filenames |
| AUD-08 | Thread/process boundaries: identify inference loop, database writer and existing workers | `[A]` | No network call inside inference loop |
| AUD-09 | Existing archives: inventory remote IDs and local-to-remote mapping without modifying files | `[A]` | Legacy assets can be reconciled or clearly marked unmapped |

## Phase 1 — Hub skeleton and local object store

| ID | Description | Status | Notes |
|---|---|---|---|
| ING-001 | Valid manifest: API creates a receiving ingestion and returns stable `upload_id`/`asset_id` | `[A]` | ING-001..ING-015 all pass |
| ING-002 | Missing required field: `422` validation error; no object/asset falsely marked complete | `[A]` | |
| ING-003 | Unknown source app/API key: `401` or `403`; no asset is created | `[A]` | |
| ING-004 | Same idempotency key and same metadata/checksum: same logical asset returned; no duplicate catalogue row | `[A]` | |
| ING-005 | Same idempotency key with different checksum/size: conflict response; original asset not overwritten | `[A]` | |
| ING-006 | Correct small-file upload: actual byte count and SHA-256 match manifest; asset becomes `LOCAL_READY` | `[A]` | |
| ING-007 | Large-file upload: streamed upload completes without loading the whole file into RAM | `[A]` | Streaming SHA-256 verification |
| ING-008 | Declared size mismatch: upload rejected; incomplete staging file quarantined/removed safely | `[A]` | |
| ING-009 | Declared checksum mismatch: upload rejected; asset not marked ready | `[A]` | |
| ING-010 | Duplicate file bytes under a different source asset ID: two provenance records can exist; stored object may be reused only if dedup implemented correctly | `[A]` | Deduplication at object level |
| ING-011 | Same filename, different bytes: two assets remain separate and retrieve the correct bytes | `[A]` | |
| ING-012 | Unsafe/odd filename: stored object path remains hash-derived; filename safely normalized for display/download | `[A]` | |
| ING-013 | Metadata limits: oversized/deep JSON, invalid timestamps and unsupported types rejected or bounded | `[A]` | |
| ING-014 | MIME mismatch: actual content handled safely; untrusted MIME not used to execute/render active content | `[A]` | |
| ING-015 | Concurrent duplicate submissions: uniqueness/idempotency constraints prevent duplicate logical assets | `[A]` | UNIQUE constraint test |

## Phase 2 — Durable jobs and recovery

| ID | Description | Status | Notes |
|---|---|---|---|
| ISO-001 | LDH running normally: Run INGRAV and publish a representative sample set | `[A]` | Detector continues; outbox drains; no direct Drive operation in inference |
| ISO-002 | LDH process stopped: Stop LDH API, continue INGRAV capture | `[A]` | INGRAV continues recording; outbox remains pending |
| ISO-003 | LDH responds slowly: Add controlled delay to ingestion endpoint | `[A]` | Producer worker retries/backs off; detector thread does not wait |
| ISO-004 | Internet/Drive offline: Disconnect WAN or use provider fault injection | `[A]` | Local ingestion remains usable; Drive queue backs off |
| ISO-005 | Producer worker killed: Kill adapter while pending items exist | `[A]` | Expired lease recovered and items delivered once |
| ISO-006 | Duplicate outbox delivery: Replay same outbox item multiple times | `[A]` | One logical hub asset; producer maps to same `hub_asset_id` |
| ISO-007 | DB busy/locked: Hold a short competing SQLite transaction under controlled test | `[A]` | Adapter backs off safely; detector does not enter unbounded wait |
| ISO-008 | Large backlog: Queue a bounded batch while detector runs | `[A]` | Queue drains at configured rate without unacceptable degradation |

## Phase 3 — Owner security, APIs and UI

| ID | Description | Status | Notes |
|---|---|---|---|
| SEC-001 | Unauthenticated asset listing: `401`/login redirect; no metadata leak | `[A]` | |
| SEC-002 | Unauthenticated original media: `401`; no bytes returned | `[A]` | |
| SEC-003 | Unauthenticated thumbnail: `401`; thumbnails are not a public side channel | `[A]` | |
| SEC-004 | Invalid/revoked source key: Ingestion rejected; key cannot query owner data | `[A]` | |
| SEC-005 | Cross-source key abuse: INGRAV key cannot impersonate another registered source app | `[A]` | |
| SEC-006 | Session cookie: `HttpOnly`, `SameSite` and HTTPS `Secure` settings are correct | `[A]` | Cookie flags tested |
| SEC-007 | CSRF: State-changing cookie-authenticated requests without valid CSRF token are rejected | `[A]` | |
| SEC-008 | Login brute force: Rate limit/cooldown works and failures are audited | `[A]` | |
| SEC-009 | Password storage: No plaintext or reversible password is stored; Argon2id hash is used | `[A]` | |
| SEC-010 | Session revocation: Logout/revocation invalidates old session token | `[A]` | |
| SEC-011 | Path traversal: Malicious IDs/filenames cannot access arbitrary filesystem paths | `[A]` | Content containment tested |
| SEC-012 | SQL injection: Search/sort/filter values are parameterized/allowlisted | `[A]` | |
| SEC-013 | Content sniffing: Download response uses safe content headers; active HTML/SVG not rendered unsafely | `[A]` | |
| SEC-014 | API error leakage: Stack traces, secrets, local paths and OAuth tokens absent from client-facing errors | `[A]` | |
| SEC-015 | Audit trail: Logins, failures, downloads, exports, retries and administrative actions produce audit events | `[A]` | |
| SEC-016 | Secret scanning: Git history/working tree does not contain `.env`, credentials, tokens, DBs or test evidence | `[A]` | `.gitignore` excludes secrets |
| SEC-017 | Network exposure: API is loopback-only by default; no router port-forward/public Funnel configured | `[A]` | |

## Phase 4 — Google Drive provider (optional replica)

| ID | Description | Status | Notes |
|---|---|---|---|
| DRV-001 | OAuth bootstrap: User authorizes the intended account; refresh token stored outside Git with restrictive permissions | `[P]` | Requires operator Google Cloud OAuth credentials |
| DRV-002 | Scope validation: Selected OAuth scope provides only the access required by the chosen folder/file model | `[P]` | Tested with fake provider; live needs creds |
| DRV-003 | Create app root: LDH creates or accesses its configured private root folder and stores its folder ID | `[P]` | `ldh drive-auth` command |
| DRV-004 | Existing folder limitation: App does not assume `drive.file` can enumerate every pre-existing personal Drive folder; selection flow/permission design is tested | `[P]` | |
| DRV-005 | Small upload: Uploaded bytes and returned metadata are verified | `[A]` | Tested with fake provider |
| DRV-006 | Large/resumable upload: Simulate interruption and resume/retry without incorrect `VERIFIED` state | `[A]` | |
| DRV-007 | Remote metadata: Returned `file_id`, size, MIME type, parent and checksum (when available) are persisted | `[A]` | |
| DRV-008 | Remote checksum: Remote MD5 and size match local source; if no comparable checksum exists, remote bytes downloaded and SHA-256 checked | `[A]` | |
| DRV-009 | Network loss mid-upload: Item enters retryable state; local copy remains intact | `[A]` | |
| DRV-010 | Rate limit / 5xx: Exponential backoff with jitter; no rapid retry loop | `[A]` | |
| DRV-011 | Invalid credential / revoked consent: Worker reports actionable auth failure; no unbounded retry loop | `[A]` | |
| DRV-012 | Remote permission denied: Item is not marked verified; local copy remains available | `[A]` | |
| DRV-013 | Remote deletion: Manually remove a test remote object; hub marks remote location missing after verification attempt | `[A]` | |
| DRV-014 | Remote retrieval: Clear only the test cache, download by stored file ID, verify bytes and serve through authenticated LDH endpoint | `[A]` | |
| DRV-015 | No public sharing: Verify test assets are not shared with `anyone` or public domains by default | `[A]` | |
| DRV-016 | Credential isolation: Browser requests and JavaScript bundles contain no OAuth token, refresh token or service-account key | `[A]` | |
| DRV-017 | Local deletion disabled: Confirm a verified upload does not delete the original local object in v1 | `[A]` | |

## Phase 5 — Producer SDK and INGRAV adapter

| ID | Description | Status | Notes |
|---|---|---|---|
| ISO-001 | LDH running normally (see above) | `[A]` | |
| ISO-002 | LDH process stopped (see above) | `[A]` | |
| ISO-003 | LDH responds slowly (see above) | `[A]` | |
| ISO-004 | Internet/Drive offline (see above) | `[A]` | |
| ISO-005 | Producer worker killed (see above) | `[A]` | |
| ISO-006 | Duplicate outbox delivery (see above) | `[A]` | |
| ISO-007 | DB busy/locked (see above) | `[A]` | |
| ISO-008 | Large backlog (see above) | `[A]` | |
| INGRAV audit | Read-only audit of local INGRAV clone at `/home/naman/automated_tracker`; exact schema/evidence flow/Drive findings recorded | `[A]` | `docs/INGRAV_INTEGRATION_AUDIT.md` |
| INGRAV-side changes | `ldh_outbox` table, `ingrav_ldh_worker`, settings — must be applied inside INGRAV repo after audit review | `[P]` | Outside this repo's scope |
| Live INGRAV isolation/performance measurement (ISO-001..008) on target hardware | `[M]` | Operator-run on target hardware |

## Phase 6 — Controlled migration and operational deployment

| ID | Description | Status | Notes |
|---|---|---|---|
| BAK-001 | Database backup: Backup completes while API/worker are active and passes integrity check | `[A]` | |
| BAK-002 | Object backup: All `READY` local objects are included and checksums are recorded | `[A]` | |
| BAK-003 | Full restore to new directory: Restored hub starts with the same asset IDs, metadata and object hashes | `[A]` | |
| BAK-004 | Missing object after restore: Hub flags the inconsistency; it does not report local availability as true | `[A]` | |
| BAK-005 | Drive-assisted restore: For a remote-verified test asset, fetch by saved remote ID and verify SHA-256 against catalogue | `[A]` | |
| BAK-006 | Token unavailable: Hub still serves local objects when Drive credentials are absent/expired | `[A]` | |
| BAK-007 | Backup retention: Old backup removal does not remove current live data or the only recoverable copy | `[A]` | |
| BAK-008 | Recovery drill: Documented restore steps completed by someone other than the original implementer | `[M]` | Operator-run drill on target host |
| NET-001 | Localhost: `http://127.0.0.1:8787` works only from the host during initial setup | `[A]` | |
| NET-002 | LAN allowlist: When enabled, only intended private subnet/devices can reach the service | `[M]` | Operator configuration |
| NET-003 | Tailscale Serve: Service is reachable from an authorized tailnet device over HTTPS | `[M]` | Operator deployment |
| NET-004 | Unauthorized tailnet device: Access is denied by tailnet policy and application login remains required | `[M]` | Operator policy |
| NET-005 | Cellular remote access: Phone on cellular with Tailscale connected can access the private service; no public router port-forward used | `[M]` | Operator deployment |
| NET-006 | Tailscale Funnel: Confirm Funnel is not enabled for this service | `[A]` | |
| NET-007 | Reboot: systemd restarts the intended services; no duplicate workers/processes appear | `[A]` | |
| NET-008 | API restart: API restart does not corrupt pending worker jobs or the catalogue | `[A]` | |
| NET-009 | Worker restart: Worker resumes/reclaims expired jobs safely | `[A]` | |
| NET-010 | Logs: Logs rotate and do not contain credentials, raw tokens or sensitive content | `[A]` | |

## Release checklist (from `docs/VALIDATION.md` §15)

- [ ] Actual INGRAV integration audit completed and reviewed.
- [ ] Hub database and object store live outside the repository.
- [ ] Local ingestion and idempotency tests pass.
- [ ] Interrupted upload and process-kill recovery tests pass.
- [ ] Producer isolation tests pass with LDH offline and slow.
- [ ] Drive upload/download/checksum tests pass in a dedicated test folder.
- [ ] Local source files retained by default; no implicit delete path exists.
- [ ] Authentication and API-key isolation tests pass.
- [ ] Path traversal and CSRF tests pass.
- [ ] Backup and restore drill passes.
- [ ] Resource measurements meet the agreed target-hardware budget.
- [ ] Localhost, LAN and Tailscale exposure match the deployment policy.
- [ ] No public sharing, public tunnel or router port-forward is configured.
- [ ] Logs and audit history are inspectable without leaking secrets.
- [ ] Legacy Drive uploader ownership and cutover plan are documented.
- [ ] Operator notes include service start/stop, credential rotation and recovery.
