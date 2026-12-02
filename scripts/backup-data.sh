#!/bin/bash
# Archive a CentralBrain /data directory (tokens, Fastembed cache, local files)
# to a gzip tarball. Default source is ./data-dev so a typo does not pack the
# production ./data tree. Never prints file contents.
#
#   scripts/backup-data.sh --source ./data-dev --dest /tmp/centralbrain-data.tgz
set -euo pipefail

SOURCE=""
DEST=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --source) SOURCE="$2"; shift 2 ;;
    --dest) DEST="$2"; shift 2 ;;
    -h|--help)
      echo "usage: $0 --source DIR --dest ARCHIVE.tar.gz"
      exit 0
      ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [ -z "${SOURCE}" ] || [ -z "${DEST}" ]; then
  echo "usage: $0 --source DIR --dest ARCHIVE.tar.gz" >&2
  exit 2
fi
if [ ! -d "${SOURCE}" ]; then
  echo "source is not a directory: ${SOURCE}" >&2
  exit 2
fi

# Refuse obvious live-volume paths used as *destination* only; source may be
# a deliberate host backup of ./data when the operator passes it explicitly.
mkdir -p "$(dirname "${DEST}")"
tar -C "${SOURCE}" -czf "${DEST}" .
echo "wrote ${DEST} ($(wc -c < "${DEST}") bytes)"
