#!/bin/bash
# Runs only on first Postgres data-dir init (empty volume).
# Restore a dump only if one is mounted at /opt/centralbrain/restore.dmp.
# Otherwise create the vector extension and leave schema creation to the app.
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -c "CREATE EXTENSION IF NOT EXISTS vector;"

if [ -f /opt/centralbrain/restore.dmp ]; then
  echo "[centralbrain] restoring mounted dump at /opt/centralbrain/restore.dmp..."
  pg_restore --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" --no-owner --no-acl \
    /opt/centralbrain/restore.dmp
  echo "[centralbrain] restore finished"
else
  echo "[centralbrain] no dump mounted; starting with an empty database (app will initialize the schema)"
fi
