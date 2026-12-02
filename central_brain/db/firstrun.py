"""First-run detection and guards (Phase 8).

The one-shot Compose service ``bootstrap`` (docker/bootstrap/bootstrap.sh)
takes the pre-upgrade dump and performs restore-on-empty, because it ships
``pg_dump``/``pg_restore`` 16. This module is the app-side half: it runs in
``main()`` before Alembic so the app refuses to start on a lost volume even
when it is started with ``--no-deps``, and it records the install marker and
``system_meta`` after a successful start.

States:

- ``existing``  schema present: migrate in place.
- ``fresh``     empty database, no marker: create a blank brain.
- ``lost``      empty database but the marker exists: refuse unless
                CENTRALBRAIN_ALLOW_BLANK_REINIT is set (or bootstrap restored).
- ``partial``   tables exist but not the CentralBrain schema: refuse.
"""

from __future__ import annotations

import json
import os
import secrets
import socket
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import psycopg

from central_brain.db.migrate import _psycopg_url, refuse_host_5432

MARKER_NAME = ".centralbrain-install"
_TRUE = {"1", "true", "yes", "on"}


class FirstRunError(RuntimeError):
    pass


@dataclass(frozen=True)
class DbState:
    state: str  # existing | fresh | lost | partial
    table_count: int
    has_memories: bool
    marker_present: bool


def marker_path(data_dir: str | os.PathLike[str] | None = None) -> Path:
    if data_dir is None:
        raw = (
            os.environ.get("CENTRALBRAIN_DATA_DIR")
            or ""
        ).strip()
        if raw:
            data_dir = raw
        else:
            token_path = (
                os.environ.get("CENTRALBRAIN_ADMIN_TOKEN_PATH")
                or "/data/admin.token"
            )
            data_dir = str(Path(token_path).parent)
    return Path(data_dir) / MARKER_NAME


def _allow_blank_reinit() -> bool:
    return (os.environ.get("CENTRALBRAIN_ALLOW_BLANK_REINIT") or "").strip().lower() in _TRUE


def inspect_database(url: str, *, data_dir: str | os.PathLike[str] | None = None) -> DbState:
    refuse_host_5432(url)
    with psycopg.connect(_psycopg_url(url), connect_timeout=5) as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) FROM pg_tables WHERE schemaname = 'public'
            """
        ).fetchone()
        tables = int(row[0]) if row else 0
        mem = conn.execute("SELECT to_regclass('public.memories')").fetchone()
        has_memories = bool(mem and mem[0])
    marker = marker_path(data_dir).exists()
    if has_memories:
        state = "existing"
    elif tables == 0:
        state = "lost" if marker else "fresh"
    else:
        state = "partial"
    return DbState(state=state, table_count=tables, has_memories=has_memories, marker_present=marker)


def guard_before_migrate(url: str, *, data_dir: str | os.PathLike[str] | None = None) -> DbState:
    """Refuse to start when the database vanished or is in an unknown state."""
    st = inspect_database(url, data_dir=data_dir)
    if st.state == "lost" and not _allow_blank_reinit():
        raise FirstRunError(
            "Install marker found but the database is empty (volume lost or replaced). "
            "Refusing to create a blank brain. To restore, run the bootstrap service with "
            "CENTRALBRAIN_RESTORE_FROM=latest; to start blank on purpose, set "
            "CENTRALBRAIN_ALLOW_BLANK_REINIT=1 for one start."
        )
    if st.state == "partial":
        raise FirstRunError(
            f"Database has {st.table_count} table(s) but no CentralBrain schema. "
            "Refusing to migrate; review the database manually."
        )
    return st


def _read_marker(path: Path) -> dict[str, object]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def record_install(
    url: str,
    *,
    state_before: str,
    revision: str | None,
    data_dir: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """Write the marker file (if missing) and upsert system_meta. Idempotent."""
    path = marker_path(data_dir)
    marker = _read_marker(path) if path.exists() else {}
    now = datetime.now(timezone.utc).isoformat()
    if not marker.get("install_id"):
        marker = {
            "install_id": marker.get("install_id") or secrets.token_hex(8),
            "created_at": now,
            "created_mode": state_before,
            "host": socket.gethostname(),
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")
        except OSError:
            pass  # read-only /data in tests; system_meta still records it
    mode = "fresh" if state_before == "fresh" else (
        "reinit" if state_before == "lost" else "existing"
    )
    with psycopg.connect(_psycopg_url(url)) as conn:
        exists = conn.execute("SELECT to_regclass('public.system_meta')").fetchone()
        if exists and exists[0]:
            entries = {
                "install": {"install_id": marker.get("install_id"), "created_at": marker.get("created_at")},
                "last_start": {"at": now, "mode": mode, "revision": revision},
            }
            for key, value in entries.items():
                conn.execute(
                    """
                    INSERT INTO system_meta (key, value, updated_at)
                    VALUES (%s, %s::jsonb, NOW())
                    ON CONFLICT (key) DO UPDATE
                        SET value = EXCLUDED.value, updated_at = NOW()
                    """,
                    (key, json.dumps(value)),
                )
            conn.execute(
                """
                INSERT INTO system_meta (key, value, updated_at)
                VALUES ('first_run', %s::jsonb, NOW())
                ON CONFLICT (key) DO NOTHING
                """,
                (json.dumps({"at": now, "mode": mode, "revision": revision}),),
            )
            conn.commit()
    return marker
