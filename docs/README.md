# Local Data Hub (LDH)

**Local-first, API-driven asset and evidence service.**

## Overview

The Local Data Hub (LDH) is a separate, local-first, API-driven asset and evidence service. It is designed to:

- Accept assets from one or more producer applications via a REST API.
- Store content-addressed objects locally (SHA-256 deduplicated).
- Optionally replicate to Google Drive as a secondary location.
- Provide a web UI for owners to manage assets, sources, and storage.
- Support backup and restore of the catalogue and objects.
- Run on loopback only by default; expose privately via Tailscale Serve.

LDH is **not** a drop-in replacement for INGRAV's database or uploader. It is a companion service that owns its own SQLite catalogue and object store. Producer adapters (including the INGRAV adapter) must be applied in the producer's repository after an audit, not within LDH core.

## Quick Start

```bash
# From the repository root
cd /home/naman/local_data_hub

# 1. Create a virtual environment
python3 -m venv .venv
source .venv/bin/activate

# 2. Install dependencies
pip install -e '.[drive,dev]'

# 3. Create data directories
mkdir -p "$HOME/.local/share/local-data-hub"/{objects/sha256,staging,cache/thumbnails,cache/remote-media,exports,logs,backups}
chmod 700 "$HOME/.local/share/local-data-hub"

# 4. Bootstrap the owner account
ldh create-owner --username admin

# 5. Set a password (required before login)
ldh set-password --username admin

# 6. Create a producer source (e.g. INGRAV)
ldh create-source --slug ingrav --name "INGRAV" --description "Industrial vision pipeline"

# 7. Create an API key for that source
ldh create-key --source ingrav --label "ingrav-cli"

# 8. Start the API (loopback only)
./scripts/dev.sh
# API at http://127.0.0.1:8787, owner UI at /, docs at /api/docs

# 9. Optional: Authorize Google Drive (only after step 8)
ldh drive-auth
# Set LDH_DRIVE_ENABLED=true in your env and restart services
```

## Repository Structure

```
local-data-hub/
├── backend/                # FastAPI + SQLite + workers
│   ├── ldh/                # Core LDH package
│   ├── tests/              # Unit, security, integration, E2E tests
│   └── ...
├── frontend/               # React + TypeScript + Vite UI
├── sdk/                    # stdlib-only Python producer SDK
├── deploy/                 # systemd unit files
├── scripts/                # dev, backup, restore CLI helpers
├── docs/                   # Architecture, validation, operations
├── examples/               # Producer demo (SDK + outbox)
└── .gitignore
```

## Documentation

- `docs/ARCHITECTURE.md` — Full system architecture and component design
- `docs/VALIDATION.md` — Validation goals, test plan, and release checklist
- `docs/API_CONTRACT.md` — Frozen REST API contract (v1)
- `docs/CRITICAL_REVIEW.md` — Critical review of design decisions and security model
- `docs/OPERATIONS.md` — Start/stop, backup/restore, key rotation, Tailscale Serve
- `docs/VALIDATION_STATUS.md` — Mapping of VALIDATION IDs to automated vs pending status
- `docs/INGRAV_INTEGRATION_AUDIT.md` — Read-only audit of local INGRAV clone

## Security Principles

1. **Local-first:** Local evidence remains available when internet or Google Drive is down.
2. **Non-blocking producers:** Producer workers submit asynchronously; inference/capture never waits for the hub or cloud.
3. **One owner per responsibility:** Source app owns domain records; hub owns asset catalogue; provider owns remote transport.
4. **Verify before state transition:** Do not call a remote copy `VERIFIED` until stored ID, byte size and checksum/integrity check have been validated.
5. **No silent deletion:** Local eviction is explicit, audited and tested separately.
6. **Idempotent delivery:** Retries cannot create duplicate logical assets.
7. **No path trust:** IDs resolve through the catalogue; clients never provide filesystem paths.
8. **Private by default:** localhost first, then controlled LAN/Tailscale; no public media URLs.
9. **Observable failures:** Every worker/job has attempts, last error, next retry and a visible state.
10. **Measure before optimizing:** Establish detector performance before and after the hub is enabled.

## Environment Configuration

Copy `.env.example` to a protected location (e.g. `/etc/local-data-hub/ldh.env`, mode 0600). Never commit real secrets.

Key variables:
- `LDH_ENV=development|production`
- `LDH_HOST=127.0.0.1` (loopback only; Tailscale Serve for private HTTPS)
- `LDH_PORT=8787`
- `LDH_DATA_DIR=/home/USER/.local/share/local-data-hub`
- `LDH_DRIVE_ENABLED=false` (enable after `ldh drive-auth`)
- `LDH_SESSION_COOKIE_SECURE=true` (must be true behind HTTPS/Tailscale)
- `LDH_LOGIN_MAX_FAILURES=5`
- `LDH_MIN_FREE_BYTES=536870912` (512 MiB readiness warning)

## License

See `pyproject.toml` for project license information.
