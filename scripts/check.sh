#!/usr/bin/env bash
# CentralBrain local quality gate (Unix). Mirror of scripts/check.ps1.
# Never uses host 5432, never reads production .env, never touches the production
# compose project `centralbrain`. Does not retag :local.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

SKIP_BUILD=0
SKIP_SCAN=0
SKIP_TESTS=0
for arg in "$@"; do
  case "$arg" in
    --skip-build) SKIP_BUILD=1 ;;
    --skip-scan) SKIP_SCAN=1 ;;
    --skip-tests) SKIP_TESTS=1 ;;
  esac
done

if [ -x "$ROOT/.venv-dev/bin/python" ]; then
  PYTHON="$ROOT/.venv-dev/bin/python"
elif [ -x "$ROOT/.venv/bin/python" ]; then
  PYTHON="$ROOT/.venv/bin/python"
else
  PYTHON="${PYTHON:-python3}"
fi

failed=0
note() { printf '  %s\n' "$1"; }
fail() { printf 'FAILED: %s\n' "$1" >&2; failed=1; }

echo "CentralBrain quality gate"
echo "root    $ROOT"
echo "python  $PYTHON"
"$PYTHON" --version

echo
echo "======== ruff ========"
if ! "$PYTHON" -m ruff check central_brain tests scripts; then
  fail ruff
else
  note "ruff: passed"
fi

echo
echo "======== mypy ========"
if ! "$PYTHON" -m mypy --version >/dev/null 2>&1; then
  echo "mypy not installed; installing into this interpreter..."
  "$PYTHON" -m pip install -q "mypy>=1.13"
fi
if ! "$PYTHON" -m mypy; then
  fail mypy
else
  note "mypy: passed (pragmatic baseline)"
fi

if [ "$SKIP_TESTS" -eq 0 ]; then
  echo
  echo "======== test database (docker-compose.test.yml, 127.0.0.1:55432) ========"
  if docker compose -f docker-compose.test.yml up -d --wait; then
    note "test-db: centralbrain-test is up on 127.0.0.1:55432"
    export CENTRALBRAIN_TEST_DATABASE_URL="postgresql://centralbrain:change-me@127.0.0.1:55432/centralbrain_test"
    case "$CENTRALBRAIN_TEST_DATABASE_URL" in
      *:5432*) echo "Refusing to run tests against host port 5432" >&2; exit 1 ;;
    esac
    echo
    echo "======== pytest ========"
    if ! "$PYTHON" -m pytest -q; then
      fail pytest
    else
      note "pytest: passed"
    fi
  else
    fail test-db
  fi
else
  note "pytest: skipped"
fi

if [ "$SKIP_BUILD" -eq 0 ]; then
  echo
  echo "======== docker build centralbrain-app:gate ========"
  if docker build -t centralbrain-app:gate .; then
    note "docker-build-app: passed (centralbrain-app:gate)"
  else
    fail docker-build-app
  fi
  echo
  echo "======== docker build centralbrain:gate ========"
  if docker build -f docker-allinone/Dockerfile -t centralbrain:gate .; then
    note "docker-build-allinone: passed (centralbrain:gate)"
  else
    fail docker-build-allinone
  fi
  if [ "$SKIP_SCAN" -eq 0 ]; then
    echo
    echo "======== image scan ========"
    scanned=0
    if docker scout --help >/dev/null 2>&1; then
      for img in centralbrain-app:gate centralbrain:gate; do
        docker scout cves "$img" && scanned=1 || note "docker scout reported issues or failed for $img"
      done
      note "image scan: docker scout ran"
    else
      echo "docker scout not available; trying aquasec/trivy via docker run"
      for img in centralbrain-app:gate centralbrain:gate; do
        if docker run --rm -v /var/run/docker.sock:/var/run/docker.sock aquasec/trivy:latest image --scanners vuln --severity HIGH,CRITICAL --exit-code 0 "$img"; then
          scanned=1
          note "trivy: completed for $img (HIGH/CRITICAL reported, non-blocking exit)"
        else
          note "trivy: failed to run for $img"
        fi
      done
      if [ "$scanned" -eq 0 ]; then
        note "image scan: neither docker scout nor trivy was available; report as missing, not a build failure"
      fi
    fi
  else
    note "image scan: skipped"
  fi
else
  note "docker build / scan: skipped"
fi

echo
echo "======== quality gate summary ========"
if [ "$failed" -ne 0 ]; then
  echo "FAILED"
  exit 1
fi
echo "PASSED"
exit 0
