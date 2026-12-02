"""Alembic upgrade from empty, and stamp + upgrade of a Acme dump copy."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

import psycopg
import pytest
from central_brain.db.backup import restore_database, verify_custom_dump
from central_brain.db.migrate import (
    apply_migrations,
    current_revision,
    refuse_host_5432,
    schema_present,
)

ROOT = Path(__file__).resolve().parents[1]
TEST_PG = "centralbrain-test-pg"


def _base_dsn() -> str:
    import os

    dsn = (
        (os.environ.get("CENTRALBRAIN_TEST_DATABASE_URL") or "").strip()
    )
    if not dsn:
        pytest.skip("CENTRALBRAIN_TEST_DATABASE_URL is not set")
    parsed = urlparse(dsn)
    if parsed.port == 5432 and (parsed.hostname or "") in {"127.0.0.1", "localhost"}:
        pytest.fail("refusing to use host port 5432 for migration tests")
    return dsn


def _admin_dsn(dsn: str) -> str:
    parsed = urlparse(dsn)
    return parsed._replace(path="/postgres").geturl()


def _db_url(dsn: str, name: str) -> str:
    return urlparse(dsn)._replace(path=f"/{name}").geturl()


def _create_database(dsn: str, name: str) -> str:
    admin = _admin_dsn(dsn)
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = %s AND pid <> pg_backend_pid()",
            (name,),
        )
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        conn.execute(f'CREATE DATABASE "{name}"')
    return _db_url(dsn, name)


def _drop_database(dsn: str, name: str) -> None:
    admin = _admin_dsn(dsn)
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = %s AND pid <> pg_backend_pid()",
            (name,),
        )
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def _acme_dump() -> Path:
    data = ROOT / "data"
    patterns = (
        "backup-pre-searchfix-*.dmp",
        "backup-pre-phase2-deploy-*.dmp",
        "backup-pre-compose-migration-*.dmp",
    )
    found: list[Path] = []
    for pattern in patterns:
        found.extend(sorted(data.glob(pattern)))
    if not found:
        pytest.skip("no Acme dump in data/ for stamp+upgrade tests")
    path = found[-1]
    verify_custom_dump(path)
    return path


def _counts(url: str) -> tuple[int, int, int, int]:
    with psycopg.connect(url) as conn:
        projects = conn.execute("SELECT count(*) FROM projects").fetchone()[0]
        memories = conn.execute("SELECT count(*) FROM memories").fetchone()[0]
        active = conn.execute(
            "SELECT count(*) FROM memories WHERE status = 'active'"
        ).fetchone()[0]
        superseded = conn.execute(
            "SELECT count(*) FROM memories WHERE status = 'superseded'"
        ).fetchone()[0]
    return int(projects), int(memories), int(active), int(superseded)


def _alembic_head() -> str:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config("alembic.ini")
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert len(heads) == 1
    return heads[0]


def test_refuse_host_5432() -> None:
    with pytest.raises(RuntimeError, match="5432"):
        refuse_host_5432("postgresql://centralbrain:x@127.0.0.1:5432/centralbrain")


def test_upgrade_from_empty() -> None:
    dsn = _base_dsn()
    name = "centralbrain_empty_mig"
    url = _create_database(dsn, name)
    try:
        assert schema_present(url) is False
        result = apply_migrations(url)
        assert result.stamped is False
        assert result.revision == _alembic_head()
        assert schema_present(url) is True
        assert current_revision(url) == _alembic_head()
        with psycopg.connect(url) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                )
            }
        for required in ("memories", "users", "projects", "alembic_version"):
            assert required in tables
    finally:
        _drop_database(dsn, name)


def test_stamp_and_upgrade_acme_copy() -> None:
    dsn = _base_dsn()
    name = "centralbrain_acme_mig"
    dump = _acme_dump()
    url = _create_database(dsn, name)
    try:
        restore_database(url, dump, docker_container=TEST_PG, clean=False)
        assert schema_present(url) is True
        assert current_revision(url) is None
        projects, memories, active, superseded = _counts(url)
        assert projects == 1
        assert memories == 194
        assert active == 193
        assert superseded == 1

        result = apply_migrations(url)
        assert result.stamped is True
        assert result.revision == _alembic_head()
        assert current_revision(url) == _alembic_head()
        assert _counts(url) == (projects, memories, active, superseded)
        with psycopg.connect(url) as conn:
            name_row = conn.execute("SELECT name FROM projects").fetchone()
        assert name_row and name_row[0] == "Acme"
        with psycopg.connect(url) as conn:
            assert conn.execute(
                "SELECT count(*) FROM user_projects WHERE scope IS DISTINCT FROM 'admin'"
            ).fetchone()[0] == 0
            assert conn.execute(
                "SELECT count(*) FROM users WHERE token_expires_at IS NOT NULL OR token_revoked_at IS NOT NULL"
            ).fetchone()[0] == 0
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                )
            }
        assert "audit_log" in tables
        assert "runtime_jobs" in tables
    finally:
        _drop_database(dsn, name)
