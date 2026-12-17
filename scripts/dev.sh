#!/usr/bin/env bash
# Local development launcher for the Local Data Hub API.
# Serves the compiled frontend from frontend/dist when present and binds only to loopback.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

if [[ -f "${LDH_ENV_FILE:-$REPO_DIR/.env}" ]]; then
  # shellcheck disable=SC1090
  set -a
  source "${LDH_ENV_FILE:-$REPO_DIR/.env}"
  set +a
fi

PYTHON_BIN="${LDH_PYTHON:-$REPO_DIR/.venv/bin/python}"
if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "error: Python virtualenv not found at $PYTHON_BIN" >&2
  echo "Create it with: python3 -m venv .venv && .venv/bin/pip install -e '.[drive,dev]'" >&2
  exit 1
fi

HOST="${LDH_HOST:-127.0.0.1}"
PORT="${LDH_PORT:-8787}"

if [[ ! -f "$REPO_DIR/frontend/dist/index.html" ]]; then
  echo "note: frontend/dist not found; the UI will not be served until you run 'npm install && npm run build' in frontend/." >&2
fi

echo "Starting Local Data Hub on http://${HOST}:${PORT} (owner UI at /, API docs at /api/docs)"
exec "$PYTHON_BIN" -m uvicorn ldh.main:app --host "$HOST" --port "$PORT" --reload
