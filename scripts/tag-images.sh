#!/usr/bin/env bash
# Build and tag local CentralBrain images from the current git commit.
# Tags (does not push, does not retag :local):
#   centralbrain-app:<sha>   centralbrain-app:<version>
#   centralbrain:<sha>       centralbrain:<version>
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
if [ -x "$ROOT/.venv-dev/bin/python" ]; then
  PYTHON="$ROOT/.venv-dev/bin/python"
elif [ -x "$ROOT/.venv/bin/python" ]; then
  PYTHON="$ROOT/.venv/bin/python"
else
  PYTHON="${PYTHON:-python3}"
fi
VERSION="$("$PYTHON" -c "import tomllib, pathlib; print(tomllib.loads(pathlib.Path('pyproject.toml').read_text(encoding='utf-8'))['project']['version'])")"
PKG="$("$PYTHON" -c "import central_brain; print(central_brain.__version__)")"
if [ "$PKG" != "$VERSION" ]; then
  echo "central_brain.__version__ ($PKG) does not match pyproject.toml ($VERSION)" >&2
  exit 1
fi
SHA="$(git -C "$ROOT" rev-parse --short=12 HEAD)"
echo "version $VERSION"
echo "sha     $SHA"
echo "This script does not push and does not retag :local."
if [ "${1:-}" != "--skip-app" ]; then
  docker build -t "centralbrain-app:${SHA}" -t "centralbrain-app:${VERSION}" .
  echo "tagged centralbrain-app:${SHA} and centralbrain-app:${VERSION}"
fi
if [ "${1:-}" != "--skip-allinone" ] && [ "${2:-}" != "--skip-allinone" ]; then
  docker build -f docker-allinone/Dockerfile -t "centralbrain:${SHA}" -t "centralbrain:${VERSION}" .
  echo "tagged centralbrain:${SHA} and centralbrain:${VERSION}"
fi
