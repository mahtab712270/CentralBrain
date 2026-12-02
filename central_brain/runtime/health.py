"""Liveness and readiness probes. Health/liveness does not require Redis or LLM."""

from __future__ import annotations

from typing import Any

from central_brain.runtime.backend import get_runtime_store


def liveness_payload() -> dict[str, Any]:
    return {"status": "ok", "probe": "live"}


def readiness_payload(db: Any) -> tuple[int, dict[str, Any]]:
    """200 only when Postgres is up and Alembic is at head."""
    store = get_runtime_store()
    payload: dict[str, Any] = {
        "status": "ok",
        "probe": "ready",
        "postgres": False,
        "alembic": None,
        "redis": "up" if store.using_redis else f"fallback:{store.fallback_reason or 'in_process'}",
    }
    try:
        with db.connect() as conn:
            conn.execute("SELECT 1")
            row = conn.execute(
                "SELECT version_num FROM alembic_version LIMIT 1"
            ).fetchone()
        payload["postgres"] = True
        version = row["version_num"] if row else None
        payload["alembic"] = version
        from pathlib import Path

        from alembic.config import Config
        from alembic.script import ScriptDirectory

        cfg = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
        heads = ScriptDirectory.from_config(cfg).get_heads()
        if version and version in heads:
            return 200, payload
        from central_brain.db.migrate import is_known_revision, schema_ahead_allowed

        if version and schema_ahead_allowed() and not is_known_revision(version):
            payload["schema"] = "ahead_of_app"
            return 200, payload
        payload["status"] = "not_ready"
        payload["reason"] = "migrations_not_at_head"
        return 503, payload
    except Exception as exc:
        payload["status"] = "not_ready"
        payload["reason"] = "postgres_unavailable"
        payload["error"] = type(exc).__name__
        return 503, payload
