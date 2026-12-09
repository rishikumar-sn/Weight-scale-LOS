#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$(dirname "${BASH_SOURCE[0]}")/.."
root="$PWD"
pg="${LOS_PG_BIN:-$root/.local/postgres/usr/lib/postgresql/16/bin}"
pg_share="${LOS_PG_SHARE:-$root/.local/postgres/usr/share/postgresql/16}"
export LD_LIBRARY_PATH="$root/.local/postgres/usr/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
db_unit=embsys-los-db.service
api_unit=embsys-los.service

stop_services() {
  for unit in "$api_unit" "$db_unit"; do
    if systemctl --user is-active --quiet "$unit"; then
      systemctl --user stop "$unit"
    fi
  done
}

case "${1:-status}" in
  setup)
    python3 scripts/init-env.py
    python3 -m venv .venv
    .venv/bin/pip install -r backend/requirements.txt -r scripts/requirements.txt
    npm ci --prefix frontend
    npm run build --prefix frontend
    if [[ ! -x "$pg/postgres" ]]; then
      mkdir -p .local/pg-packages .local/postgres
      ( cd .local/pg-packages && apt-get download postgresql-16 postgresql-client-16 libpq5 )
      for package in .local/pg-packages/*.deb; do
        dpkg-deb -x "$package" .local/postgres
      done
    fi
    exec "$0" start
    ;;
  start|restart)
    if [[ "$1" == restart ]]; then
      stop_services
    fi
    test -f frontend/dist/index.html
    set -a
    source .env
    set +a
    if [[ ! -f .local/pg-data/PG_VERSION ]]; then
      "$pg/initdb" -D "$root/.local/pg-data" -L "$pg_share" --username=los \
        --auth=scram-sha-256 --encoding=UTF8 --locale=C.UTF-8 \
        --pwfile=<(printf '%s\n' "$LOS_DB_PASSWORD")
    fi
    if ! systemctl --user is-active --quiet "$db_unit"; then
      systemd-run --user --unit="$db_unit" --collect --setenv="LD_LIBRARY_PATH=$LD_LIBRARY_PATH" \
        --property=Restart=on-failure --property=RestartSec=2 \
        "$pg/postgres" -D "$root/.local/pg-data" -h 127.0.0.1 -p 55432 -k "$root/.local"
    fi
    for attempt in {1..30}; do
      if "$pg/pg_isready" -q -h "$root/.local" -p 55432; then break; fi
      sleep 1
    done
    "$pg/pg_isready" -q -h "$root/.local" -p 55432
    ( cd backend
      ../.venv/bin/python -c 'import os
import psycopg
from urllib.parse import urlsplit, urlunsplit

url = os.environ["LOS_DATABASE_URL"]
admin_url = urlunsplit(urlsplit(url)._replace(path="/postgres"))
with psycopg.connect(admin_url, autocommit=True) as conn:
    if conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", ("embsys_los",)).fetchone() is None:
        conn.execute("CREATE DATABASE embsys_los")
'
      ../.venv/bin/alembic upgrade head
      ../.venv/bin/python -m los.seed
    )
    if ! systemctl --user is-active --quiet "$api_unit"; then
      systemd-run --user --unit="$api_unit" --collect \
        --property=Restart=on-failure --property=RestartSec=2 "$root/scripts/local-api.sh"
    fi
    ;;
  stop)
    stop_services
    ;;
  status)
    systemctl --user --no-pager status "$api_unit" "$db_unit"
    ;;
  *)
    printf 'Usage: %s {setup|start|restart|stop|status}\n' "$0" >&2
    exit 2
    ;;
esac
