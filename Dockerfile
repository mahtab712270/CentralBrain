# Multi-stage app image for CentralBrain (compose service `app`).
# Build: docker build -t centralbrain-app:<tag> .
# Do not retag :local unless you intend to update the production compose image name.
# Non-root (uid 1000) and HEALTHCHECK are required.

FROM python:3.12-slim-bookworm AS builder

# Apply available Debian security/package updates (does not clear CVEs Debian has not patched yet).
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

ENV VIRTUAL_ENV=/opt/venv
RUN python -m venv "$VIRTUAL_ENV"
ENV PATH="$VIRTUAL_ENV/bin:$PATH"

WORKDIR /build
COPY requirements.txt .
RUN pip install --no-cache-dir -U "pip>=26.2" \
    && pip install --no-cache-dir -r requirements.txt \
    && pip install --no-cache-dir -U "setuptools>=84.1.0"

FROM python:3.12-slim-bookworm AS runtime

RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip install --no-cache-dir -U "pip>=26.2" "setuptools>=84.1.0" \
    && useradd --create-home --uid 1000 --shell /usr/sbin/nologin app \
    && mkdir -p /data /app \
    && chown -R app:app /data /app

COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

WORKDIR /app
COPY --chown=app:app central_brain/ central_brain/
COPY --chown=app:app scripts/ scripts/
COPY --chown=app:app alembic.ini alembic.ini
COPY --chown=app:app migrations/ migrations/

USER app

ENV CENTRALBRAIN_HOST=0.0.0.0 \
    CENTRALBRAIN_PORT=8765 \
    CENTRALBRAIN_ADMIN_TOKEN_PATH=/data/admin.token \
    FASTEMBED_CACHE_PATH=/data/.fastembed
# CENTRALBRAIN_DATABASE_URL is required at runtime.

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=180s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=3)"

CMD ["python", "-u", "-m", "central_brain"]
