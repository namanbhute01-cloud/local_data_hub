# Local Data Hub — Operations Guide

## 1. Starting and Stopping Services

### 1.1 Development (loopback only)
```bash
# From the repository root
cd /home/naman/local_data_hub

# Create and activate venv if not already done
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[drive,dev]'

# Start the API (loopback only, Tailscale Serve for private tailnet access later)
./scripts/dev.sh

# The API will be at http://127.0.0.1:8787
# Owner UI at /, API docs at /api/docs
```

### 1.2 Systemd services (production)
```bash
# Enable and start the API
sudo systemctl enable --now ldh-api.service
# Check: systemctl status ldh-api.service

# Enable and start the maintenance worker
sudo systemctl enable --now ldh-maintenance-worker.service

# Enable and start the Drive worker (only after drive-auth)
sudo systemctl enable --now ldh-drive-worker.service

# Backup timer (daily at random time within 15min window)
sudo systemctl enable --now ldh-backup.timer
# Manual trigger: sudo systemctl trigger ldh-backup.timer
# Or: sudo ldh backup --keep 14
```

### 1.3 Stopping services
```bash
sudo systemctl stop ldh-api.service
sudo systemctl stop ldh-maintenance-worker.service
sudo systemctl stop ldh-drive-worker.service
```

### 1.4 CLI commands
```bash
# Bootstrap owner (run once)
ldh create-owner --username admin

# Set password after first login
ldh set-password --username admin

# Create a producer source
ldh create-source --slug ingrav --name "INGRAV" --description "Industrial vision pipeline"

# Create an API key for that source
ldh create-key --source ingrav --label "ingrav-cli"

# List sources and keys
ldh list-sources --show-keys

# Verify all local objects
ldh verify-all

# Create a backup
ldh backup --keep 14

# Restore a backup (API and workers must be stopped first; target dir must not exist or be empty)
ldh restore --from /var/local-data-hub/backups/ldh-backup-20261218T120000.000000Z

# Expire stale uploads
ldh expire-uploads

# Drive OAuth authorization (run once; follow browser flow)
ldh drive-auth --root-folder-id <folder-id>

# Check status
ldh status
```

## 2. Data Directory Layout
```
$LDH_DATA_DIR (default: $HOME/.local/share/local-data-hub)
├── ldh.sqlite3            # SQLite catalogue (WAL mode)
├── objects/
│   └── sha256/<first2>/<sha256>  # Content-addressed object store
├── staging/               # Temporary staging for in-progress uploads
├── quarantine/            # Quarantined failed uploads
├── cache/
│   ├── thumbnails/        # Generated JPEG thumbnails
│   └── remote-media/      # Google Drive cache
├── exports/               # CSV/JSON export artifacts
├── logs/                  # Application logs
├── backups/               # Consistent backup directories (ldh-backup-*)
├── oauth_client_secret.json  # (optional) Google Cloud OAuth client secret
└── drive_token.json       # (optional) Google Drive OAuth token (mode 0600)
```

## 3. Backup and Restore

### 3.1 Creating a backup
```bash
# Online backup (safe while API/workers are running)
ldh backup            # uses $LDH_DATA_DIR/backups default
ldh backup --dest /safe/location --keep 30  # keep only newest 30
```

The backup includes:
- SQLite database snapshot via online backup API (includes WAL)
- All `READY` local objects with SHA-256 verification
- Manifest with asset catalogue and object checksums
- Best-effort audit event `backup.created` written to live DB

### 3.2 Restoring a backup
```bash
# The target data directory must not exist or must be empty
ldh restore --from /path/to/backup/directory
```

Restore verifies every backed-up object hash before reporting success. The API and both workers must be stopped before restoring.

### 3.3 Retention
```bash
ldh backup --keep 14  # keep only the 14 newest backup directories
```

## 4. Credential and Key Rotation

### 4.1 Owner password change
```bash
ldh set-password --username admin
# Revokes all active sessions.
```

### 4.2 API key revocation
```bash
ldh revoke-key --prefix <key-prefix>
# Or by id: ldh revoke-key --id <credential-id>
```

### 4.3 Source enable/disable
```bash
ldh enable-source --slug ingrav    # re-enable after disable
ldh disable-source --slug ingrav   # blocks immediate; assets preserved
```

## 5. Tailscale Serve (private HTTPS endpoint)
```bash
# After the API is running and tested on loopback:
sudo tailscale serve --bg 8787
# Confirm: tailscale serve status
# The service is now reachable from authorized tailnet devices over HTTPS.

# Do NOT use Tailscale Funnel for this private evidence service.
# Keep authentication enabled even behind Tailscale.
```

## 6. Troubleshooting

### 6.1 API won't start
- Check `ldh-api.service` logs: `journalctl -u ldh-api.service -f`
- Verify data dir is writable and not full (`LDH_MIN_FREE_BYTES` default 512 MiB)
- Ensure no other process binds port 8787

### 6.2 Uploads fail / expire
- Check `LDH_UPLOAD_EXPIRY_HOURS` setting
- Run `ldh expire-uploads` to reconcile stale uploads
- Inspect `/v1/storage/status` for worker heartbeat staleness

### 6.3 Drive not working
- Ensure `LDH_DRIVE_ENABLED=true` in env
- Run `ldh drive-auth` to store OAuth token and root folder ID
- Check `journalctl -u ldh-drive-worker.service` for worker errors

### 6.4 Restore fails
- Verify target data dir is empty/non-existent before restoring
- Check backup manifest integrity (`manifest.json` `sha256`)
- Ensure the backup was created by this version of LDH (format v1)
