"""Apply versioned schema changes with Alembic.

Existing databases that already have the current schema but no Alembic
version table are stamped at the baseline revision, then upgraded to head.
Fresh databases are created by ``alembic upgrade head``. New DDL must land
in Alembic revisions, not in ``Database._init_schema``.

Online commands refuse the host Postgres on localhost:5432 unless they run
inside Docker (or CENTRALBRAIN_ALLOW_LOCAL_5432 is set), so the owner's
existing instance cannot be migrated by accident.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import psycopg
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
BASELINE_REVISION = "0001_baseline"

# Revisions that only ADD tables/columns which older apps ignore. Rolling the
# app back past them only needs the version marker moved (data is kept):
# ``python -m central_brain.db.migrate --rollback-stamp <older revision>``.
# Re-upgrading later is safe because their DDL is idempotent (IF NOT EXISTS).
ADDITIVE_REVISIONS: dict[str, str] = {
    "0004_teams_spaces": "0003_rbac_bootstrap",
    "0005_bots_tokens": "0004_teams_spaces",
    "0006_connectors": "0005_bots_tokens",
    "0007_governance": "0006_connectors",
    "0008_clients": "0007_governance",
    "0009_code_graph": "0008_clients",
    "0010_people": "0009_code_graph",
    "0011_decisions": "0010_people",
    "0012_meetings": "0011_decisions",
    "0013_playbooks": "0012_meetings",
    "0014_notifications": "0013_playbooks",
}
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}


@dataclass(frozen=True)
class MigrationResult:
    revision: str | None
    stamped: bool
    upgraded: bool


def _in_docker() -> bool:
    return Path("/.dockerenv").exists()


def _allow_local_5432() -> bool:
    raw = (os.environ.get("CENTRALBRAIN_ALLOW_LOCAL_5432") or "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    return _in_docker()


def is_local_5432(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    port = parsed.port if parsed.port is not None else 5432
    return host in _LOCAL_HOSTS and int(port) == 5432


def refuse_host_5432(url: str) -> None:
    if is_local_5432(url) and not _allow_local_5432():
        raise RuntimeError(
            "Refusing to run schema migrations against localhost port 5432 "
            "(existing host Postgres). Use a throwaway instance on another "
            "port such as 55432, or set CENTRALBRAIN_ALLOW_LOCAL_5432 only "
            "inside a container that ships its own Postgres."
        )


def sqlalchemy_url(url: str) -> str:
    raw = (url or "").strip()
    if raw.startswith("postgresql://"):
        return "postgresql+psycopg://" + raw[len("postgresql://") :]
    return raw


def alembic_config(url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", sqlalchemy_url(url))
    return cfg


def wait_for_postgres(url: str, *, attempts: int = 30, delay_sec: float = 1.0) -> None:
    refuse_host_5432(url)
    last: Exception | None = None
    for _ in range(max(1, attempts)):
        try:
            with psycopg.connect(url, connect_timeout=3) as conn:
                conn.execute("SELECT 1")
            return
        except Exception as exc:  # noqa: BLE001 — retry until deadline
            last = exc
            time.sleep(delay_sec)
    raise RuntimeError(f"PostgreSQL was not ready: {last}") from last


def _psycopg_url(url: str) -> str:
    if url.startswith("postgresql+psycopg://"):
        return "postgresql://" + url[len("postgresql+psycopg://") :]
    return url


def schema_present(url: str) -> bool:
    with psycopg.connect(_psycopg_url(url)) as conn:
        row = conn.execute(
            "SELECT to_regclass('public.memories')"
        ).fetchone()
        return bool(row and row[0])


def current_revision(url: str) -> str | None:
    engine = create_engine(sqlalchemy_url(url))
    try:
        with engine.connect() as connection:
            context = MigrationContext.configure(connection)
            return context.get_current_revision()
    finally:
        engine.dispose()


def schema_ahead_allowed() -> bool:
    """CENTRALBRAIN_ALLOW_SCHEMA_AHEAD: run on a database migrated by a newer app."""
    raw = (os.environ.get("CENTRALBRAIN_ALLOW_SCHEMA_AHEAD") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def is_known_revision(revision: str | None, url: str | None = None) -> bool:
    if revision is None:
        return True
    cfg = alembic_config(url) if url else Config(str(ROOT / "alembic.ini"))
    try:
        return ScriptDirectory.from_config(cfg).get_revision(revision) is not None
    except Exception:  # noqa: BLE001 - unknown revision id
        return False


def rollback_stamp(url: str, target: str) -> str:
    """Move the version marker back across additive revisions only (keeps all data)."""
    refuse_host_5432(url)
    current = current_revision(url)
    if current == target:
        return target
    chain: list[str] = []
    rev = current
    while rev in ADDITIVE_REVISIONS and rev != target:
        chain.append(rev)
        rev = ADDITIVE_REVISIONS[rev]
    if rev != target:
        raise RuntimeError(
            f"Refusing rollback-stamp from {current!r} to {target!r}: "
            "only additive revisions can be stamped back"
        )
    command.stamp(alembic_config(url), target, purge=True)
    logger.info("Rollback-stamped %s -> %s (data kept; passed %s)", current, target, chain)
    return target


def apply_migrations(url: str, *, wait: bool = True) -> MigrationResult:
    """Stamp an unversioned existing database, then upgrade to head."""
    refuse_host_5432(url)
    if wait:
        wait_for_postgres(url)
    cfg = alembic_config(url)
    stamped = False
    existing = schema_present(url)
    revision_before = current_revision(url) if existing else None
    if revision_before is not None and not is_known_revision(revision_before, url):
        if schema_ahead_allowed():
            logger.warning(
                "Database revision %s is newer than this app; running without migrating "
                "(CENTRALBRAIN_ALLOW_SCHEMA_AHEAD)", revision_before,
            )
            return MigrationResult(revision=revision_before, stamped=False, upgraded=False)
        raise RuntimeError(
            f"Database revision {revision_before!r} is newer than this app. Roll back with "
            "--rollback-stamp, or set CENTRALBRAIN_ALLOW_SCHEMA_AHEAD=1"
        )
    if existing and revision_before is None:
        logger.info("Unversioned schema detected; stamping at %s", BASELINE_REVISION)
        command.stamp(cfg, BASELINE_REVISION)
        stamped = True
    command.upgrade(cfg, "head")
    revision = current_revision(url)
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    if revision not in heads:
        raise RuntimeError(
            f"Database revision {revision!r} is not at Alembic head {heads!r}"
        )
    return MigrationResult(revision=revision, stamped=stamped, upgraded=True)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    import argparse

    from central_brain.settings import SettingsError, load_and_validate_boot_settings

    parser = argparse.ArgumentParser(prog="python -m central_brain.db.migrate")
    parser.add_argument(
        "--rollback-stamp",
        metavar="REVISION",
        help="move the version marker back across additive revisions (keeps data)",
    )
    args = parser.parse_args()
    try:
        settings = load_and_validate_boot_settings()
        url = settings.require_database_url()
    except SettingsError as exc:
        raise SystemExit(f"Invalid configuration: {exc}") from exc
    if args.rollback_stamp:
        print(f"Schema version marker now {rollback_stamp(url, args.rollback_stamp)} (data kept)")
        return
    result = apply_migrations(url)
    action = "stamped and upgraded" if result.stamped else "upgraded"
    print(f"Schema {action} to {result.revision}")


if __name__ == "__main__":
    main()
