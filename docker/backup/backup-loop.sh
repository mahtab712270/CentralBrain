#!/bin/bash
# Periodic pg_dump of the CentralBrain database over the Compose network.
# Optionally also archives BACKUP_DATA_DIR (the app /data mount) into the same
# backup volume. Does not publish or use host port 5432.
set -euo pipefail

POSTGRES_USER="${POSTGRES_USER:-centralbrain}"
POSTGRES_DB="${POSTGRES_DB:-centralbrain}"
INTERVAL="${BACKUP_INTERVAL_SEC:-86400}"
KEEP="${BACKUP_KEEP:-7}"
DEST_DIR="${BACKUP_DIR:-/backups}"
DATA_DIR="${BACKUP_DATA_DIR:-}"

mkdir -p "${DEST_DIR}"
export PGPASSWORD="${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is required}"

echo "backup job ready; interval=${INTERVAL}s keep=${KEEP} dest=${DEST_DIR} data=${DATA_DIR:-unset}"

backup_data() {
  local ts="$1"
  if [ -z "${DATA_DIR}" ] || [ ! -d "${DATA_DIR}" ]; then
    return 0
  fi
  local dest="${DEST_DIR}/centralbrain-data-${ts}.tar.gz"
  echo "archiving ${DATA_DIR} to ${dest}"
  # Include tokens, settings, and the Fastembed cache. The archive is a backup,
  # not a secret store to be committed.
  tar -C "${DATA_DIR}" -czf "${dest}" .
  echo "wrote ${dest}"
}

while true; do
  ts="$(date +%Y%m%d-%H%M%S)"
  dest="${DEST_DIR}/centralbrain-${ts}.dmp"
  echo "dumping ${POSTGRES_DB} to ${dest}"
  pg_dump -h postgres -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" -Fc -f "${dest}"
  echo "wrote ${dest}"
  backup_data "${ts}"
  # Keep the newest KEEP dumps and the newest KEEP data archives.
  mapfile -t existing < <(ls -1t "${DEST_DIR}"/centralbrain-*.dmp 2>/dev/null || true)
  if [ "${#existing[@]}" -gt "${KEEP}" ]; then
    for old in "${existing[@]:${KEEP}}"; do
      rm -f "${old}"
      echo "pruned ${old}"
    done
  fi
  mapfile -t data_existing < <(ls -1t "${DEST_DIR}"/centralbrain-data-*.tar.gz 2>/dev/null || true)
  if [ "${#data_existing[@]}" -gt "${KEEP}" ]; then
    for old in "${data_existing[@]:${KEEP}}"; do
      rm -f "${old}"
      echo "pruned ${old}"
    done
  fi
  sleep "${INTERVAL}"
done
