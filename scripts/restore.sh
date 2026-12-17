#!/usr/bin/env bash
# Restore a Local Data Hub backup into a new or empty data directory.
# The API and workers must be stopped before restoring.
# Usage: scripts/restore.sh --from BACKUP_DIR [--data-dir DIR]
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

if [[ $# -eq 0 ]]; then
  echo "usage: $0 --from BACKUP_DIR [--data-dir DIR]" >&2
  exit 2
fi

echo "Restore target: ${LDH_RESTORE_TARGET:-${LDH_DATA_DIR:-default data dir}}"
echo "The API and both workers must be stopped; the target directory must not exist or must be empty." >&2
echo "The existing directory is never overwritten; restore verifies every backed-up object hash before reporting success." >&2

exec "${LDH[@]}" restore "$@"
