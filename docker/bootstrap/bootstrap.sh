#!/bin/bash
# CentralBrain first-run bootstrap (Phase 8). One-shot; runs before `app`.
#
# Cases:
#   A existing schema      -> if a migration is pending: verified pg_dump to
#                             BACKUP_DIR/pre-upgrade-<rev>-to-<head>-<ts>.dmp
#   B empty DB + restore   -> pg_restore newest verified dump (or a named one)
#   C empty DB, no marker  -> nothing to do; the app creates a blank brain
#   D empty DB + marker    -> REFUSE (volume lost); exit 1
#   E partial schema       -> REFUSE; exit 1
#
# Never restores into a database that has any table. Never prints secrets.
# Talks to Postgres over the Compose network only (never host port 5432).
set -euo pipefail

PGHOST="${PGHOST:-postgres}"
PGPORT="${PGPORT:-5432}"
POSTGRES_USER="${POSTGRES_USER:-centralbrain}"
POSTGRES_DB="${POSTGRES_DB:-centralbrain}"
BACKUP_DIR="${BACKUP_DIR:-/backups}"
DATA_DIR="${DATA_DIR:-/data}"
MIGRATIONS_DIR="${MIGRATIONS_DIR:-/opt/centralbrain/migrations}"
RESTORE_FROM="${CENTRALBRAIN_RESTORE_FROM:-}"
ALLOW_BLANK="${CENTRALBRAIN_ALLOW_BLANK_REINIT:-}"
KEEP="${PREUPGRADE_KEEP:-5}"
MARKER="${DATA_DIR}/.centralbrain-install"
export PGHOST PGPORT
export PGPASSWORD="${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is required}"

log() { echo "bootstrap: $*"; }
die() { echo "bootstrap: ERROR: $*" >&2; exit 1; }
truthy() { case "${1,,}" in 1|true|yes|on) return 0 ;; *) return 1 ;; esac; }

case "${PGHOST}" in
  localhost|127.0.0.1|::1)
    if [ "${PGPORT}" = "5432" ] && ! truthy "${CENTRALBRAIN_ALLOW_LOCAL_5432:-}"; then
      die "refusing localhost:5432 (host Postgres). Use the Compose service 'postgres'."
    fi
    ;;
esac

mkdir -p "${BACKUP_DIR}" "${DATA_DIR}"
exec 9>"${DATA_DIR}/.bootstrap.lock"
if command -v flock >/dev/null 2>&1; then
  flock -n 9 || die "another bootstrap is running"
fi

q() { psql -X -qAt -v ON_ERROR_STOP=1 -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" -c "$1"; }

for _ in $(seq 1 60); do
  if pg_isready -q -U "${POSTGRES_USER}" -d "${POSTGRES_DB}"; then break; fi
  sleep 1
done
pg_isready -q -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" || die "Postgres is not ready"

code_head() {
  local revs downs r
  [ -d "${MIGRATIONS_DIR}" ] || { echo ""; return; }
  revs=$(grep -ho '^revision: str = "[^"]*"' "${MIGRATIONS_DIR}"/*.py 2>/dev/null | sed 's/.*= "\(.*\)"/\1/' || true)
  downs=$(grep -ho '^down_revision: [^=]*= "[^"]*"' "${MIGRATIONS_DIR}"/*.py 2>/dev/null | sed 's/.*= "\(.*\)"/\1/' || true)
  for r in ${revs}; do
    if ! grep -qx "${r}" <<<"${downs}"; then echo "${r}"; return; fi
  done
  echo ""
}

verify_dump() {
  local f="$1"
  [ -s "${f}" ] || return 1
  pg_restore --list "${f}" >/dev/null 2>&1
}

prune_preupgrade() {
  mapfile -t existing < <(ls -1t "${BACKUP_DIR}"/pre-upgrade-*.dmp 2>/dev/null || true)
  if [ "${#existing[@]}" -gt "${KEEP}" ]; then
    for old in "${existing[@]:${KEEP}}"; do
      rm -f "${old}" "${old%.dmp}.json"
      log "pruned ${old}"
    done
  fi
}

tables=$(q "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")
has_memories=$(q "SELECT to_regclass('public.memories') IS NOT NULL")
head=$(code_head)
log "tables=${tables} has_memories=${has_memories} code_head=${head:-unknown} marker=$([ -f "${MARKER}" ] && echo yes || echo no)"

# --- Case A: existing install --------------------------------------------
if [ "${has_memories}" = "t" ]; then
  rev="none"
  if [ "$(q "SELECT to_regclass('public.alembic_version') IS NOT NULL")" = "t" ]; then
    rev=$(q "SELECT COALESCE(max(version_num), 'none') FROM alembic_version")
  fi
  if [ -n "${head}" ] && [ "${rev}" = "${head}" ]; then
    log "case A: existing install at head ${rev}; no dump needed"
    exit 0
  fi
  ts="$(date -u +%Y%m%d-%H%M%S)"
  dest="${BACKUP_DIR}/pre-upgrade-${rev}-to-${head:-unknown}-${ts}.dmp"
  log "case A: migration pending (${rev} -> ${head:-unknown}); dumping to ${dest}"
  pg_dump -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" -Fc -f "${dest}.partial"
  verify_dump "${dest}.partial" || { rm -f "${dest}.partial"; die "pre-upgrade dump failed verification"; }
  mv "${dest}.partial" "${dest}"
  mem=$(q "SELECT count(*) FROM memories")
  usr=$(q "SELECT count(*) FROM users")
  prj=$(q "SELECT count(*) FROM projects")
  printf '{"from":"%s","to":"%s","at":"%s","memories":%s,"users":%s,"projects":%s,"bytes":%s}\n' \
    "${rev}" "${head:-unknown}" "${ts}" "${mem}" "${usr}" "${prj}" "$(stat -c %s "${dest}")" > "${dest%.dmp}.json"
  log "case A: verified dump ok (memories=${mem} users=${usr} projects=${prj})"
  prune_preupgrade
  exit 0
fi

# --- Case E: unknown partial schema --------------------------------------
if [ "${tables}" != "0" ]; then
  die "case E: database has ${tables} table(s) but no CentralBrain schema; refusing (review manually)"
fi

# --- Case B: empty database + restore source ------------------------------
if [ -n "${RESTORE_FROM}" ]; then
  src=""
  if [ "${RESTORE_FROM}" = "latest" ]; then
    while IFS= read -r f; do
      if verify_dump "${f}"; then src="${f}"; break; fi
      log "skipping unreadable dump ${f}"
    done < <(ls -1t "${BACKUP_DIR}"/*.dmp 2>/dev/null || true)
    [ -n "${src}" ] || die "case B: CENTRALBRAIN_RESTORE_FROM=latest but no readable dump in ${BACKUP_DIR}"
  else
    src="${RESTORE_FROM}"
    case "${src}" in /*) ;; *) src="${BACKUP_DIR}/${src}" ;; esac
    verify_dump "${src}" || die "case B: ${src} is missing or not a readable pg_dump -Fc file"
  fi
  log "case B: empty database; restoring ${src}"
  if ! pg_restore --no-owner --no-privileges --exit-on-error \
        -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" "${src}"; then
    log "case B: restore failed; resetting schema public so nothing half-restored remains"
    q "DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public;" || true
    die "case B: restore failed"
  fi
  [ "$(q "SELECT to_regclass('public.memories') IS NOT NULL")" = "t" ] || die "case B: restored DB has no memories table"
  mem=$(q "SELECT count(*) FROM memories")
  usr=$(q "SELECT count(*) FROM users")
  [ "${usr}" -gt 0 ] || die "case B: restored DB has no users"
  log "case B: restored ok (memories=${mem} users=${usr}); the app will migrate to head"
  exit 0
fi

# --- Case D: install marker present but the database is empty -------------
if [ -f "${MARKER}" ] && ! truthy "${ALLOW_BLANK}"; then
  die "case D: install marker found but the database is empty (volume lost?). Set CENTRALBRAIN_RESTORE_FROM=latest to restore, or CENTRALBRAIN_ALLOW_BLANK_REINIT=1 to start blank on purpose."
fi

# --- Case C: fresh install ------------------------------------------------
log "case C: fresh install; the app will create a blank, migrated database and one super_admin"
exit 0
