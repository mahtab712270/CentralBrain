"""Backup/restore routine against throwaway Postgres (never host 5432)."""

from __future__ import annotations

from pathlib import Path

import pytest
from central_brain.db.backup import (
    backup_database,
    restore_database,
    verify_custom_dump,
)
from central_brain.db.migrate import apply_migrations, current_revision

# Reuse helpers from the migration tests
from tests.test_alembic_migrate import (
    TEST_PG,
    _acme_dump,
    _base_dsn,
    _counts,
    _create_database,
    _drop_database,
)


def script_head() -> str:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    heads = ScriptDirectory.from_config(Config("alembic.ini")).get_heads()
    assert len(heads) == 1
    return heads[0]


def test_backup_refuses_host_5432(tmp_path: Path) -> None:
    with pytest.raises(Exception, match="5432"):
        backup_database(
            "postgresql://centralbrain:x@127.0.0.1:5432/centralbrain",
            tmp_path / "x.dmp",
        )


def test_dump_and_restore_roundtrip(tmp_path: Path) -> None:
    dsn = _base_dsn()
    src_name = "centralbrain_backup_src"
    dst_name = "centralbrain_backup_dst"
    src = _create_database(dsn, src_name)
    dst = _create_database(dsn, dst_name)
    dump_path = tmp_path / "roundtrip.dmp"
    try:
        restore_database(src, _acme_dump(), docker_container=TEST_PG, clean=False)
        apply_migrations(src)
        expected = _counts(src)
        assert current_revision(src) == script_head()

        backup_database(src, dump_path, docker_container=TEST_PG)
        verify_custom_dump(dump_path)
        assert dump_path.stat().st_size > 100_000

        restore_database(dst, dump_path, docker_container=TEST_PG, clean=True)
        # alembic_version comes along with the dump
        apply_migrations(dst)
        assert current_revision(dst) == script_head()
        assert _counts(dst) == expected
    finally:
        _drop_database(dsn, src_name)
        _drop_database(dsn, dst_name)
