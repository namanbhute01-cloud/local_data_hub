#!/usr/bin/env bash
# Create a consistent Local Data Hub backup (SQLite online backup + object store + manifest).
# Usage: scripts/backup.sh [--dest DIR] [--keep N]
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${LDH_ENV_FILE:-/etc/local-data-hub/ldh.env}"
if [[ -r "$ENV_FILE" ]]; then
  # shellcheck disable=SC1090
  set -a
  source "$ENV_FILE"
  set +a
elif [[ -r "$REPO_DIR/.env" ]]; then
  # shellcheck disable=SC1091
  set -a
  source "$REPO_DIR/.env"
  set +a
fi

if [[ -n "${LDH_BIN:-}" ]]; then
  LDH=("$LDH_BIN")
elif [[ -x "$REPO_DIR/.venv/bin/ldh" ]]; then
  LDH=("$REPO_DIR/.venv/bin/ldh")
else
  LDH=("ldh")
fi

# Backup is safe while the API/workers are running (SQLite online backup API);
# tar-like copying of a live database file is NOT a substitute for this command.
exec "${LDH[@]}" backup "$@"
