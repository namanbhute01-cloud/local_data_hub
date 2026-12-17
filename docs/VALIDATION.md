# Local Data Hub — Validation and Acceptance Plan

**Document status:** Required test plan before operational use  
**System under test:** `local-data-hub` (LDH), its storage providers and producer adapters  
**First integration:** INGRAV  
**Principle:** A feature is not complete because its UI looks correct. It is complete only when data integrity, isolation, recovery, authorization and resource behavior have been tested.

---

## 1. Validation goals

The validation programme must demonstrate that:

1. LDH can be run independently of INGRAV and can accept data from more than one producer application.
2. INGRAV's camera/detection pipeline does not block when LDH or Google Drive is slow, offline or restarting.
3. Every completed asset has stable identity, correct metadata and byte-level integrity.
4. Repeated submissions and worker restarts do not create duplicate logical assets or lose pending work.
5. Local and remote copies are represented accurately; an upload is never mistaken for verified storage.
6. The web UI and API expose only authorized assets and never expose host paths or cloud credentials.
7. Backup and restore can recover both catalogue metadata and binary objects.
8. The system is usable on the target host without unacceptable impact on the producer application.

## 2. Non-negotiable release gates

Do not connect the live INGRAV pipeline to LDH or enable cloud replication until these gates pass:

- **G1 — Baseline audit:** actual INGRAV schema, evidence save flow, current Drive uploader and cleanup behavior are documented.
- **G2 — Local integrity:** upload, SHA-256 verification, idempotency and crash recovery tests pass.
- **G3 — Isolation:** producer continues to capture/process while LDH is stopped or deliberately slow.
- **G4 — Security:** authentication, API-key scope, path traversal, CSRF and media authorization tests pass.
- **G5 — Recovery:** backup restore and remote restore tests pass.
- **G6 — Operations:** service restart, disk usage, logs, health checks and private network access are validated.

A failing gate blocks rollout. Do not mark a failed case as passed because a manual happy-path demo worked.

## 3. Test environment and test data

### 3.1 Environments

Run tests in three progressively realistic environments:

| Environment | Purpose | Network |
|---|---|---|
| Unit/local test | API, hashing, database, job logic, authorization | No network dependency; fake provider |
| Integration test | Real filesystem, SQLite, worker process and Google Drive test folder | Controlled internet access |
| Producer staging | INGRAV adapter, camera/video test source and LDH outage simulation | Localhost first; then trusted LAN/Tailscale |

Use a separate test data directory and a separate Drive test root. Never run destructive tests against production evidence or the real archive folder.

### 3.2 Fixture set

Create and preserve a known fixture bundle:

- one small JPEG image;
- one large JPEG image (larger than 5 MB);
- one PNG;
- one PDF;
- one UTF-8 CSV with commas, quotes, newlines and non-ASCII characters;
- one JSON file;
- two different files with the same display filename;
- two copies of the exact same bytes under different source asset IDs;
- one intentionally truncated/corrupted file;
- one zero-byte file if zero-byte artifacts are allowed (otherwise assert rejection).

Generate a fixture manifest containing expected byte sizes and SHA-256 digests. The fixture manifest—not a UI display—is the source of truth for integrity assertions.

## 4. Producer and INGRAV baseline audit

Complete this before editing the producer.

| ID | Test / inspection | Method | Pass condition |
|---|---|---|---|
| AUD-01 | Git safety | Record branch, commit and `git status`; create a backup branch/copy | Existing user changes are preserved and recoverable |
| AUD-02 | Database location | Trace actual configuration/runtime path | One authoritative INGRAV DB path is documented |
| AUD-03 | Schema | Inspect `.schema` and `PRAGMA table_info` for relevant tables | Actual fields/keys are documented; no guessed names |
| AUD-04 | Evidence lifecycle | Trace code that selects, writes, renames and deletes image files | Every save/delete location and caller is documented |
| AUD-05 | CSV generation | Trace report creation and export fields | Live DB records and CSV snapshot behavior are distinguished |
| AUD-06 | Drive integration | Inspect OAuth, token path, folder creation, upload, verification, retry and cleanup code | Current uploader ownership and delete conditions are known |
| AUD-07 | Stable identity | Determine whether every evidence image has a stable record/event ID | Adapter idempotency key can be created without using filenames alone |
| AUD-08 | Thread/process boundaries | Identify inference loop, database writer and existing workers | No network call is required inside the inference loop |
| AUD-09 | Existing archives | Inventory remote IDs and local-to-remote mapping without modifying files | Legacy assets can be reconciled or clearly marked unmapped |

Store evidence and findings in `docs/INGRAV_INTEGRATION_AUDIT.md`.

## 5. Unit tests — catalogue and ingestion

| ID | Test | Expected result |
|---|---|---|
| ING-001 | Valid manifest | API creates a receiving ingestion and returns stable `upload_id`/`asset_id` |
| ING-002 | Missing required field | `422` validation error; no object/asset falsely marked complete |
| ING-003 | Unknown source app/API key | `401` or `403`; no asset is created |
| ING-004 | Same idempotency key and same metadata/checksum | Same logical asset is returned; no duplicate catalogue row |
| ING-005 | Same idempotency key with different checksum/size | Conflict response; original asset is not overwritten |
| ING-006 | Correct small-file upload | Actual byte count and SHA-256 match manifest; asset becomes `LOCAL_READY` |
| ING-007 | Large-file upload | Streamed upload completes without loading the whole file into RAM |
| ING-008 | Declared size mismatch | Upload is rejected; incomplete staging file is quarantined/removed safely |
| ING-009 | Declared checksum mismatch | Upload is rejected; asset is not marked ready |
| ING-010 | Duplicate file bytes under a different source asset ID | Two provenance records can exist; stored object may be reused only if deduplication is implemented correctly |
| ING-011 | Same filename, different bytes | Two assets remain separate and retrieve the correct bytes |
| ING-012 | Unsafe/odd filename | Stored object path remains hash-derived; filename is safely normalized for display/download |
| ING-013 | Metadata limits | Oversized/deep JSON, invalid timestamps and unsupported types are rejected or bounded |
| ING-014 | MIME mismatch | Actual content is handled safely; untrusted MIME is not used to execute/render active content |
| ING-015 | Concurrent duplicate submissions | Uniqueness/idempotency constraints prevent duplicate logical assets |

## 6. Filesystem integrity and crash recovery

| ID | Test | Procedure | Pass condition |
|---|---|---|---|
| FS-001 | Partial upload | Kill API during a file transfer | No partial object is visible as `READY` |
| FS-002 | API crash after staging write | Restart API and run recovery | Stale staging item is reconciled or expired safely |
| FS-003 | Crash around atomic rename | Kill process immediately before/after object move | DB and filesystem reconcile deterministically; no false-ready asset |
| FS-004 | Missing local object | Remove one test object manually | API reports local missing/attention state; it does not return a false success |
| FS-005 | Corrupted local object | Modify bytes after ingestion | Integrity audit detects SHA-256 mismatch and marks object corrupt |
| FS-006 | Path traversal | Try `../../etc/passwd`, absolute paths and encoded traversal strings in all ID/path inputs | No arbitrary file is read or returned |
| FS-007 | Symlink escape | Place a symlink pointing outside the data directory in any import/staging test path | Storage service rejects escape; no outside file is served |
| FS-008 | Disk full | Use a bounded test filesystem/partition | Ingestion fails explicitly; no incomplete asset is marked complete; existing objects remain intact |
| FS-009 | Same object path race | Concurrently upload identical bytes | One valid object remains; database references remain consistent |
| FS-010 | Permission boundary | Run services under dedicated user and inspect file modes | Secrets/data are not world-readable; object store cannot be overwritten by unrelated users |

## 7. Producer isolation and INGRAV non-interference

This is one of the most important test groups.

### 7.1 Baseline measurement

Before enabling the adapter, run the same recorded video/camera test and record:

- average and p95 frame-processing latency;
- observed processed FPS;
- CPU and RAM usage;
- number of detections/evidence images produced;
- number of source DB write errors;
- disk write throughput if available.

Repeat the same run after enabling the adapter with LDH healthy, LDH slow and LDH offline. Use the same model, input video, ROI and hardware conditions. Compare like-for-like runs; do not present the resulting values as general model performance.

### 7.2 Isolation acceptance cases

| ID | Scenario | Procedure | Pass condition |
|---|---|---|---|
| ISO-001 | LDH running normally | Run INGRAV and publish a representative sample set | Detector continues; outbox drains; no direct Drive operation occurs in inference code |
| ISO-002 | LDH process stopped | Stop LDH API, continue INGRAV capture | INGRAV continues recording detections/evidence; outbox remains pending |
| ISO-003 | LDH responds slowly | Add controlled delay to ingestion endpoint | Producer worker retries/backs off; detector thread does not wait |
| ISO-004 | Internet/Drive offline | Disconnect WAN or use provider fault injection | Local ingestion remains usable; Drive queue backs off; local evidence remains available |
| ISO-005 | Producer worker killed | Kill adapter while pending items exist | Expired lease is recovered and items are eventually delivered once |
| ISO-006 | Duplicate outbox delivery | Replay same outbox item multiple times | One logical hub asset; producer maps to the same `hub_asset_id` |
| ISO-007 | DB busy/locked | Hold a short competing SQLite transaction under controlled test | Adapter backs off safely; detector does not enter an unbounded wait |
| ISO-008 | Large backlog | Queue a bounded batch while detector runs | Queue drains at configured rate without unacceptable inference degradation |

**Performance gate:** define an acceptable p95 latency/FPS regression budget from the baseline before rollout. A suggested initial engineering target is no more than a 5% p95 latency regression under the normal configured backlog, but treat that as a target to measure—not a claimed result. If hardware cannot meet it, reduce sync concurrency, batch size or thumbnail work.

## 8. Google Drive provider tests

Run only against a dedicated test folder and test credentials.

| ID | Test | Expected result |
|---|---|---|
| DRV-001 | OAuth bootstrap | User authorizes the intended account; refresh token is stored outside Git with restrictive permissions |
| DRV-002 | Scope validation | Selected OAuth scope provides only the access required by the chosen folder/file model |
| DRV-003 | Create app root | LDH creates or accesses its configured private root folder and stores its folder ID |
| DRV-004 | Existing folder limitation | App does not assume `drive.file` can enumerate every pre-existing personal Drive folder; selection flow/permission design is tested |
| DRV-005 | Small upload | Uploaded bytes and returned metadata are verified |
| DRV-006 | Large/resumable upload | Simulate interruption and resume/retry without an incorrect `VERIFIED` state |
| DRV-007 | Remote metadata | Returned `file_id`, size, MIME type, parent and checksum (when available) are persisted |
| DRV-008 | Remote checksum | Remote MD5 and size match local source; if no comparable checksum exists, remote bytes are downloaded and SHA-256 checked |
| DRV-009 | Network loss mid-upload | Item enters retryable state; local copy remains intact |
| DRV-010 | Rate limit / 5xx | Exponential backoff with jitter; no rapid retry loop |
| DRV-011 | Invalid credential / revoked consent | Worker reports actionable auth failure; no unbounded retry loop |
| DRV-012 | Remote permission denied | Item is not marked verified; local copy remains available |
| DRV-013 | Remote deletion | Manually remove a test remote object; hub marks remote location missing after verification attempt |
| DRV-014 | Remote retrieval | Clear only the test cache, download by stored file ID, verify bytes and serve through authenticated LDH endpoint |
| DRV-015 | No public sharing | Verify test assets are not shared with `anyone` or public domains by default |
| DRV-016 | Credential isolation | Browser requests and JavaScript bundles contain no OAuth token, refresh token or service-account key |
| DRV-017 | Local deletion disabled | Confirm a verified upload does not delete the original local object in v1 |

Do not interpret HTTP upload success alone as proof of remote integrity. The state must become `VERIFIED` only after the configured metadata/checksum verification completes.

## 9. API and UI security tests

| ID | Test | Expected result |
|---|---|---|
| SEC-001 | Unauthenticated asset listing | `401`/login redirect; no metadata leak |
| SEC-002 | Unauthenticated original media | `401`; no bytes returned |
| SEC-003 | Unauthenticated thumbnail | `401`; thumbnails are not a public side channel |
| SEC-004 | Invalid/revoked source key | Ingestion rejected; key cannot query owner data |
| SEC-005 | Cross-source key abuse | INGRAV key cannot impersonate another registered source app |
| SEC-006 | Session cookie | `HttpOnly`, `SameSite` and HTTPS `Secure` settings are correct |
| SEC-007 | CSRF | State-changing cookie-authenticated requests without valid CSRF token are rejected |
| SEC-008 | Login brute force | Rate limit/cooldown works and failures are audited |
| SEC-009 | Password storage | No plaintext or reversible password is stored; Argon2id hash is used |
| SEC-010 | Session revocation | Logout/revocation invalidates old session token |
| SEC-011 | Path traversal | Malicious IDs/filenames cannot access arbitrary filesystem paths |
| SEC-012 | SQL injection | Search/sort/filter values are parameterized/allowlisted |
| SEC-013 | Content sniffing | Download response uses safe content headers; active HTML/SVG is not rendered unsafely |
| SEC-014 | API error leakage | Stack traces, secrets, local paths and OAuth tokens are absent from client-facing errors |
| SEC-015 | Audit trail | Logins, failures, downloads, exports, retries and administrative actions produce audit events |
| SEC-016 | Secret scanning | Git history/working tree does not contain `.env`, credentials, tokens, DBs or test evidence |
| SEC-017 | Network exposure | API is loopback-only by default; no router port-forward/public Funnel is configured |

## 10. Catalogue and search tests

- Filter by source application, asset type, tag and date range.
- Sort by creation time with stable tie-breaking.
- Paginate with server-enforced maximum page size.
- Search duplicate filenames and confirm source application and asset ID disambiguate results.
- Confirm asset metadata accurately distinguishes observed model output from unverified business interpretation.
- Confirm assets from two source applications never overwrite each other even if they use the same source record ID.
- Confirm CSV files are listed as artifacts; CSV preview handles quotes, commas, multiline values and UTF-8.
- Confirm a stored CSV is labelled as a snapshot, not as live source database data.
- Confirm deleting/disabling a source application does not silently delete its assets.

## 11. Storage, backup and restore tests

Back up the SQLite database using SQLite's backup mechanism or a coordinated safe backup procedure. Do not merely copy the main `.sqlite3` file while WAL activity is in progress and assume the backup is complete. Back up object files and catalogue metadata as a consistent recovery set.

| ID | Test | Expected result |
|---|---|---|
| BAK-001 | Database backup | Backup completes while API/worker are active and passes integrity check |
| BAK-002 | Object backup | All `READY` local objects are included and checksums are recorded |
| BAK-003 | Full restore to new directory | Restored hub starts with the same asset IDs, metadata and object hashes |
| BAK-004 | Missing object after restore | Hub flags the inconsistency; it does not report local availability as true |
| BAK-005 | Drive-assisted restore | For a remote-verified test asset, fetch by saved remote ID and verify SHA-256 against catalogue |
| BAK-006 | Token unavailable | Hub still serves local objects when Drive credentials are absent/expired |
| BAK-007 | Backup retention | Old backup removal does not remove current live data or the only recoverable copy |
| BAK-008 | Recovery drill | Documented restore steps are completed by someone other than the original implementer |

Keep at least one backup on a different physical device/location for real protection against disk failure. A second folder on the same disk is not a full backup.

## 12. Resource and performance tests

Measure on the actual target laptop/host. Do not copy benchmark claims from Frigate, Viseron or another machine and present them as LDH results.

Measure:

- API idle and active RAM;
- CPU during thumbnail generation and remote sync;
- disk growth for original files, thumbnails, cache and SQLite WAL;
- search/list latency at expected asset counts;
- original media response time from local store, cache and Drive;
- Drive queue throughput under the configured single-worker baseline;
- producer p95 frame latency and observed FPS with hub off/on.

Acceptance criteria to define before deployment:

- API remains responsive during a bounded upload/thumbnail workload.
- List endpoints always paginate; no page response attempts to load the whole catalogue into RAM.
- Large upload/download paths stream data rather than loading the entire file into memory.
- Cache size stays within configured caps.
- Disk-full warning is visible before the object store fills the filesystem.
- Producer performance remains within the agreed regression budget.
- Worker concurrency can be reduced to one or paused without losing queued jobs.

## 13. Network and deployment tests

| ID | Test | Expected result |
|---|---|---|
| NET-001 | Localhost | `http://127.0.0.1:8787` works only from the host during initial setup |
| NET-002 | LAN allowlist | When enabled, only intended private subnet/devices can reach the service |
| NET-003 | Tailscale Serve | Service is reachable from an authorized tailnet device over HTTPS |
| NET-004 | Unauthorized tailnet device | Access is denied by tailnet policy and application login remains required |
| NET-005 | Cellular remote access | Phone on cellular with Tailscale connected can access the private service; no public router port-forward is used |
| NET-006 | Tailscale Funnel | Confirm Funnel is not enabled for this service |
| NET-007 | Reboot | systemd restarts the intended services; no duplicate workers/processes appear |
| NET-008 | API restart | API restart does not corrupt pending worker jobs or the catalogue |
| NET-009 | Worker restart | Worker resumes/reclaims expired jobs safely |
| NET-010 | Logs | Logs rotate and do not contain credentials, raw tokens or sensitive content |

## 14. Manual end-to-end acceptance scenarios

### E2E-01 — New local image from INGRAV

1. Run LDH in local-only mode.
2. Run INGRAV using a short recorded video or controlled test source.
3. Produce a small number of selected evidence images.
4. Confirm INGRAV outbox entries appear and drain.
5. Open LDH's asset gallery and locate each image.
6. Compare the source file and LDH object SHA-256.
7. Open the asset detail and confirm camera/class/confidence/track metadata are shown as source-provided facts.

**Pass:** all selected images arrive once, are byte-identical and link back to their INGRAV source records.

### E2E-02 — LDH outage while INGRAV runs

1. Stop the LDH API.
2. Continue the same INGRAV test source.
3. Confirm detection/evidence records continue to be generated.
4. Confirm outbox items remain pending and source images remain intact.
5. Restart LDH and the adapter worker.
6. Confirm the queue drains idempotently.

**Pass:** no detection interruption, no lost evidence and no duplicate hub assets.

### E2E-03 — Google Drive outage and recovery

1. Enable Drive for a test root.
2. Upload and verify a test asset.
3. Disconnect internet or inject a retryable provider failure during a second upload.
4. Confirm the second asset remains locally accessible and enters retry state.
5. Restore connectivity and let the worker retry.
6. Verify remote file ID, size and checksum.
7. Clear the test remote cache and retrieve the remote copy through LDH.

**Pass:** local access remains available throughout; remote state only becomes verified after integrity validation.

### E2E-04 — Restore from backup

1. Create a database/object backup.
2. Stop the test services.
3. Restore into a different data directory.
4. Start LDH against the restored directory.
5. Open a sample image and download a CSV.
6. Compare hashes and catalogue counts with the backup manifest.

**Pass:** metadata and bytes are recovered and the restored instance behaves normally.

## 15. Release checklist

Use this checklist for a release candidate. A release is blocked by any unchecked mandatory item.

- [ ] Actual INGRAV integration audit completed and reviewed.
- [ ] Hub database and object store live outside the repository.
- [ ] Local ingestion and idempotency tests pass.
- [ ] Interrupted upload and process-kill recovery tests pass.
- [ ] Producer isolation tests pass with LDH offline and slow.
- [ ] Drive upload/download/checksum tests pass in a dedicated test folder.
- [ ] Local source files are retained by default; no implicit delete path exists.
- [ ] Authentication and API-key isolation tests pass.
- [ ] Path traversal and CSRF tests pass.
- [ ] Backup and restore drill passes.
- [ ] Resource measurements meet the agreed target-hardware budget.
- [ ] Localhost, LAN and Tailscale exposure match the deployment policy.
- [ ] No public sharing, public tunnel or router port-forward is configured.
- [ ] Logs and audit history are inspectable without leaking secrets.
- [ ] Legacy Drive uploader ownership and cutover plan are documented.
- [ ] Operator notes include service start/stop, credential rotation and recovery.

## 16. Defect severity and release decision

| Severity | Example | Release decision |
|---|---|---|
| Critical | Data loss, arbitrary file disclosure, unauthenticated evidence access, local deletion before verification, detector blocked by remote I/O | Stop release immediately |
| High | Duplicate/missing assets, checksum mismatch, broken recovery, OAuth token loss, unbounded retry or disk growth | Block release until fixed |
| Medium | Incorrect filter, stale status badge, UI layout fault, non-critical cache issue | Can be accepted only with documented workaround and owner |
| Low | Cosmetic spacing, minor wording, non-blocking UI polish | May be scheduled after release |

Every defect should record: ID, reproduction steps, expected/actual behavior, logs, affected version, severity, fix commit and retest evidence.

## 17. What must be demonstrated before calling the platform production-ready

A successful screen recording of the gallery is not enough. Demonstrate these five outcomes:

1. **Independence:** LDH starts and operates with no INGRAV process running, and a second sample producer can submit an asset through the same API.
2. **Resilience:** INGRAV keeps working when LDH and Drive are unavailable; queued assets are delivered later without duplication.
3. **Integrity:** every completed asset can be checked against its expected SHA-256, including after remote retrieval and backup restore.
4. **Security:** unauthenticated users cannot list, preview or download evidence; no raw path or Drive credential reaches the browser.
5. **Recoverability:** the catalogue and object store can be restored to another directory/device and verified.

Only after these are demonstrated should the project be described as a reusable data/evidence platform rather than a prototype gallery.
