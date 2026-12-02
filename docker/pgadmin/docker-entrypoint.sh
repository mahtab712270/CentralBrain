#!/bin/sh
# Generate a pgpass file and servers.json from Compose env, then start pgAdmin.
# Passwords come from the container environment and are not committed.
set -eu

POSTGRES_USER="${POSTGRES_USER:-centralbrain}"
POSTGRES_PASSWORD="${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is required}"
POSTGRES_DB="${POSTGRES_DB:-centralbrain}"
PASSFILE="/tmp/pgpass"
SERVERS_OUT="/tmp/servers.json"
TEMPLATE="${SERVERS_JSON_TEMPLATE:-/opt/centralbrain/servers.json.template}"

printf '%s\n' "postgres:5432:*:${POSTGRES_USER}:${POSTGRES_PASSWORD}" > "${PASSFILE}"
chmod 600 "${PASSFILE}"
chown 5050:5050 "${PASSFILE}" 2>/dev/null || true

sed -e "s|__POSTGRES_USER__|${POSTGRES_USER}|g" \
    -e "s|__POSTGRES_DB__|${POSTGRES_DB}|g" \
    "${TEMPLATE}" > "${SERVERS_OUT}"
chown 5050:5050 "${SERVERS_OUT}" 2>/dev/null || true
chmod 600 "${SERVERS_OUT}" 2>/dev/null || true
export PGADMIN_SERVER_JSON_FILE="${SERVERS_OUT}"

if [ -x /entrypoint.sh ]; then
  exec /entrypoint.sh "$@"
fi
exec entrypoint.sh "$@"
