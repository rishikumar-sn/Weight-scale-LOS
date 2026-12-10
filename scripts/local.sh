#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$(dirname "${BASH_SOURCE[0]}")/.."
root="$PWD"
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
db_unit=embsys-los-db.service
api_unit=embsys-los.service

load_env() {
  source .env
  pg="${LOS_PG_BIN:-$root/.local/postgres/usr/lib/postgresql/16/bin}"
  pg_share="${LOS_PG_SHARE:-$root/.local/postgres/usr/share/postgresql/16}"
  export LD_LIBRARY_PATH="$root/.local/postgres/usr/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
}

stop_services() {
  for unit in "$api_unit" "$db_unit"; do
    if [[ "$(systemctl --user show -p LoadState --value "$unit")" != not-found ]]; then
      systemctl --user stop "$unit"
    fi
  done
}

install_units() {
  # Escape the checkout path for a quoted systemd Exec command.
  local unit_root="${root//\\/\\\\}"
  unit_root="${unit_root//\"/\\\"}"
  unit_root="${unit_root//%/%%}"

  # The previous launcher used transient units under these same names.
  if [[ "$(systemctl --user show -p Transient --value "$api_unit")" == yes ||
        "$(systemctl --user show -p Transient --value "$db_unit")" == yes ]]; then
    stop_services
  fi

  mkdir -p "$unit_dir"
  cat > "$unit_dir/$db_unit" <<UNIT
[Unit]
Description=EMBSYS LOS PostgreSQL
StartLimitIntervalSec=0

[Service]
Type=exec
ExecStart=:"$unit_root/scripts/local.sh" run-db
Restart=always
RestartSec=5s
KillMode=mixed
KillSignal=SIGINT
UNIT

  cat > "$unit_dir/$api_unit" <<UNIT
[Unit]
Description=EMBSYS LOS web and API
Wants=$db_unit
After=$db_unit
StartLimitIntervalSec=0

[Service]
Type=exec
ExecStartPre=:"$unit_root/scripts/local.sh" prepare-api
ExecStart=:"$unit_root/scripts/local-api.sh"
ExecReload=:"$unit_root/scripts/local.sh" prepare-api
Restart=always
RestartSec=5s
TimeoutStartSec=120s

[Install]
WantedBy=default.target
UNIT
  systemctl --user daemon-reload
}

case "${1:-status}" in
  setup)
    python3 scripts/init-env.py
    load_env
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
  enable-boot)
    test -f .env
    test -f frontend/dist/index.html
    load_env
    test -x "$pg/postgres"
    test -x .venv/bin/uvicorn
    if [[ "$(loginctl show-user "$(id -un)" -p Linger --value)" != yes ]]; then
      loginctl enable-linger "$(id -un)"
    fi
    install_units
    systemctl --user enable --now "$api_unit"
    ;;
  start|restart)
    test -f frontend/dist/index.html
    if [[ ! -f "$unit_dir/$api_unit" || ! -f "$unit_dir/$db_unit" ]]; then
      install_units
    fi
    if [[ "$1" == restart ]]; then
      stop_services
    elif systemctl --user is-active --quiet "$api_unit"; then
      exec systemctl --user reload "$api_unit"
    fi
    systemctl --user start "$api_unit"
    ;;
  run-db)
    load_env
    if [[ ! -f .local/pg-data/PG_VERSION ]]; then
      "$pg/initdb" -D "$root/.local/pg-data" -L "$pg_share" --username=los \
        --auth=scram-sha-256 --encoding=UTF8 --locale=C.UTF-8 \
        --pwfile=<(printf '%s\n' "$LOS_DB_PASSWORD")
    fi
    exec "$pg/postgres" -D "$root/.local/pg-data" -h 127.0.0.1 -p 55432 -k "$root/.local"
    ;;
  prepare-api)
    test -f frontend/dist/index.html
    set -a
    load_env
    set +a
    for attempt in {1..30}; do
      if "$pg/pg_isready" -q -h "$root/.local" -p 55432; then break; fi
      sleep 1
    done
    "$pg/pg_isready" -q -h "$root/.local" -p 55432
    cd backend
    ../.venv/bin/python -c 'import os
import psycopg
from urllib.parse import urlsplit, urlunsplit

url = os.environ["LOS_DATABASE_URL"]
admin_url = urlunsplit(urlsplit(url)._replace(path="/postgres"))
with psycopg.connect(admin_url, autocommit=True, connect_timeout=5) as conn:
    if conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", ("embsys_los",)).fetchone() is None:
        conn.execute("CREATE DATABASE embsys_los")
'
    ../.venv/bin/alembic upgrade head
    ../.venv/bin/python -m los.seed
    ;;
  stop)
    stop_services
    ;;
  status)
    systemctl --user --no-pager status "$api_unit" "$db_unit"
    ;;
  *)
    printf 'Usage: %s {setup|enable-boot|start|restart|stop|status}\n' "$0" >&2
    exit 2
    ;;
esac
