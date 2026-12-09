#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
set -a
source .env
set +a
root="$PWD"
export LOS_WEB_DIR="$root/frontend/dist"
tls=()
if [[ -n "${LOS_TLS_CERT:-}" || -n "${LOS_TLS_KEY:-}" ]]; then
  tls=(--ssl-certfile "${LOS_TLS_CERT:?Set LOS_TLS_CERT and LOS_TLS_KEY}" --ssl-keyfile "${LOS_TLS_KEY:?Set LOS_TLS_CERT and LOS_TLS_KEY}")
fi
cd backend
exec "$root/.venv/bin/uvicorn" los.main:app --host "${LOS_BIND:-0.0.0.0}" --port "${LOS_PORT:-8080}" --no-access-log "${tls[@]}"
