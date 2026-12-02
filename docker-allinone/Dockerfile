# CentralBrain all-in-one: Postgres 16 + pgvector + Python app in a single container.
# Build from the project root:
#   docker build -f docker-allinone/Dockerfile -t centralbrain .
# Do not commit runtime.env (it contains secrets).
# Do not COPY database dumps into the image. First boot uses an empty database
# plus the app's startup migrations. To restore a gitignored dump, mount it at
# /opt/centralbrain/restore.dmp (see docs/operations.md).
#
# Python deps are installed in a builder stage into /usr/local. The official Postgres entrypoint still
# starts as root; the CentralBrain process then runs as uid 1000 (gosu app).
# HEALTHCHECK probes /health.

FROM python:3.12-slim-bookworm AS builder

RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build
COPY requirements.txt .
# Install into /usr/local so the final image only needs one copy of CPython
# and the site-packages (a separate venv would duplicate the interpreter).
RUN pip install --no-cache-dir -U pip \
    && pip install --no-cache-dir -r requirements.txt \
    && pip install --no-cache-dir -U "setuptools>=78.1.1"

FROM pgvector/pgvector:pg16

# Official CPython 3.12 plus site-packages from the builder (same Debian 12
# baseline as this Postgres image).
COPY --from=builder /usr/local /usr/local

RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        gosu \
        libexpat1 \
        libffi8 \
        libgomp1 \
        libsqlite3-0 \
    && rm -rf /var/lib/apt/lists/* \
    && python3 --version \
    && (useradd --create-home --uid 1000 --shell /usr/sbin/nologin app || true) \
    && mkdir -p /data /opt/centralbrain /app \
    && chown -R app:app /data /opt/centralbrain /app

WORKDIR /app

COPY --chown=app:app central_brain/ central_brain/
COPY --chown=app:app scripts/ scripts/
COPY --chown=app:app alembic.ini alembic.ini
COPY --chown=app:app migrations/ migrations/
COPY docker-allinone/initdb-restore.sh /docker-entrypoint-initdb.d/20-restore-centralbrain.sh
COPY docker-allinone/entrypoint.sh /usr/local/bin/centralbrain-entrypoint.sh

RUN chmod 755 /docker-entrypoint-initdb.d/20-restore-centralbrain.sh \
        /usr/local/bin/centralbrain-entrypoint.sh

ENV CENTRALBRAIN_HOST=0.0.0.0 \
    CENTRALBRAIN_PORT=8765 \
    CENTRALBRAIN_ADMIN_TOKEN_PATH=/data/admin.token \
    FASTEMBED_CACHE_PATH=/data/.fastembed

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=180s --retries=5 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=3)"

ENTRYPOINT ["/usr/local/bin/centralbrain-entrypoint.sh"]
