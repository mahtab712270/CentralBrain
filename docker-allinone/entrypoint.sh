#!/bin/bash
# Start Postgres (official entrypoint) and the CentralBrain app together.
set -euo pipefail

export POSTGRES_USER="${POSTGRES_USER:-centralbrain}"
export POSTGRES_DB="${POSTGRES_DB:-centralbrain}"
: "${POSTGRES_PASSWORD:?Set POSTGRES_PASSWORD (see docker-allinone/runtime.env)}"

export CENTRALBRAIN_HOST="${CENTRALBRAIN_HOST:-0.0.0.0}"
export CENTRALBRAIN_PORT="${CENTRALBRAIN_PORT:-8765}"
export CENTRALBRAIN_ADMIN_TOKEN_PATH="${CENTRALBRAIN_ADMIN_TOKEN_PATH:-/data/admin.token}"
export FASTEMBED_CACHE_PATH="${FASTEMBED_CACHE_PATH:-/data/.fastembed}"

mkdir -p /data "$FASTEMBED_CACHE_PATH"
if id app >/dev/null 2>&1; then
  chown -R app:app /data
fi

if [ -z "${CENTRALBRAIN_DATABASE_URL:-}" ]; then
  export CENTRALBRAIN_DATABASE_URL="postgresql://${POSTGRES_USER}:${POSTGRES_PASSWORD}@127.0.0.1:5432/${POSTGRES_DB}"
fi

echo "[centralbrain] starting PostgreSQL..."
docker-entrypoint.sh postgres &
PG_PID=$!

echo "[centralbrain] waiting for PostgreSQL (first boot may initialize the database)..."
# Wait until POSTGRES_DB exists, not just until the server accepts connections.
# On first boot the official image starts a temporary server before it creates
# the database; pg_isready can succeed too early and a failed psql would abort
# this script (set -e) before init finishes.
ready=0
for i in $(seq 1 180); do
  # The official image's temporary init server listens on the Unix socket only.
  # Wait for TCP 127.0.0.1:5432 so we do not start the app before init finishes
  # and the real postmaster is up (a mounted dump restore can take a while).
  if psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -h 127.0.0.1 -p 5432 -Atc "SELECT 1" >/dev/null 2>&1; then
    ready=1
    break
  fi
  if ! kill -0 "$PG_PID" 2>/dev/null; then
    echo "[centralbrain] PostgreSQL exited during startup" >&2
    exit 1
  fi
  sleep 1
done
if [ "$ready" -ne 1 ]; then
  echo "[centralbrain] PostgreSQL did not become ready in time" >&2
  exit 1
fi
echo "[centralbrain] PostgreSQL is ready"
export CENTRALBRAIN_ALLOW_LOCAL_5432="${CENTRALBRAIN_ALLOW_LOCAL_5432:-true}"

# Fallback if this volume was created without the init hook.
# Restore only when a dump is mounted; otherwise the app creates the schema.
memories_regclass="$(psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "SELECT to_regclass('public.memories')" 2>/dev/null || true)"
if [ "$memories_regclass" != "memories" ]; then
  psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "CREATE EXTENSION IF NOT EXISTS vector;"
  if [ -f /opt/centralbrain/restore.dmp ]; then
    echo "[centralbrain] memories table missing; restoring mounted dump..."
    pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --no-acl /opt/centralbrain/restore.dmp
  else
    echo "[centralbrain] memories table missing and no dump is mounted; the app will initialize an empty schema"
  fi
fi

echo "[centralbrain] applying Alembic migrations..."
if command -v gosu >/dev/null 2>&1 && id app >/dev/null 2>&1; then
  APP_RUN=(gosu app)
else
  APP_RUN=()
fi
"${APP_RUN[@]}" python3 -m central_brain.db.migrate
echo "[centralbrain] starting app on ${CENTRALBRAIN_HOST}:${CENTRALBRAIN_PORT}..."
cd /app
"${APP_RUN[@]}" python3 -u -m central_brain &
APP_PID=$!

shutdown() {
  echo "[centralbrain] shutting down..."
  kill -TERM "$APP_PID" 2>/dev/null || true
  kill -TERM "$PG_PID" 2>/dev/null || true
  wait "$APP_PID" 2>/dev/null || true
  wait "$PG_PID" 2>/dev/null || true
}
trap shutdown SIGTERM SIGINT

wait -n "$APP_PID" "$PG_PID" || true
status=$?
echo "[centralbrain] a process exited (status ${status}); stopping the other"
shutdown
exit "$status"
