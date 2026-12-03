"""Phase 8 first-run: detection, guards, marker, and migration 0003 safety."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import psycopg
import pytest
from alembic import command
from central_brain.db.firstrun import (
    FirstRunError,
    guard_before_migrate,
    inspect_database,
    marker_path,
    record_install,
)
from central_brain.db.migrate import alembic_config, apply_migrations, current_revision

from tests.test_alembic_migrate import _alembic_head, _base_dsn, _create_database, _drop_database

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def blank_db():
    dsn = _base_dsn()
    name = "cb_firstrun_blank"
    url = _create_database(dsn, name)
    yield url
    _drop_database(dsn, name)


def test_fresh_then_existing_and_marker(blank_db, tmp_path, monkeypatch):
    monkeypatch.delenv("CENTRALBRAIN_ALLOW_BLANK_REINIT", raising=False)
    st = guard_before_migrate(blank_db, data_dir=tmp_path)
    assert st.state == "fresh"
    result = apply_migrations(blank_db)
    assert result.revision == _alembic_head() == "0014_notifications"
    marker = record_install(blank_db, state_before=st.state, revision=result.revision, data_dir=tmp_path)
    assert marker_path(tmp_path).exists()
    again = record_install(blank_db, state_before="existing", revision=result.revision, data_dir=tmp_path)
    assert again["install_id"] == marker["install_id"]
    assert inspect_database(blank_db, data_dir=tmp_path).state == "existing"
    with psycopg.connect(blank_db) as conn:
        rows = dict(conn.execute("SELECT key, value FROM system_meta").fetchall())
    assert rows["install"]["install_id"] == marker["install_id"]
    assert rows["first_run"]["mode"] == "fresh"
    assert rows["last_start"]["mode"] == "existing"


def test_lost_volume_is_refused(blank_db, tmp_path, monkeypatch):
    monkeypatch.delenv("CENTRALBRAIN_ALLOW_BLANK_REINIT", raising=False)
    marker_path(tmp_path).write_text(json.dumps({"install_id": "abc"}), encoding="utf-8")
    assert inspect_database(blank_db, data_dir=tmp_path).state == "lost"
    with pytest.raises(FirstRunError, match="Refusing to create a blank brain"):
        guard_before_migrate(blank_db, data_dir=tmp_path)
    # nothing was created
    with psycopg.connect(blank_db) as conn:
        assert conn.execute(
            "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'"
        ).fetchone()[0] == 0
    monkeypatch.setenv("CENTRALBRAIN_ALLOW_BLANK_REINIT", "1")
    assert guard_before_migrate(blank_db, data_dir=tmp_path).state == "lost"


def test_partial_schema_is_refused(blank_db, tmp_path):
    with psycopg.connect(blank_db) as conn:
        conn.execute("CREATE TABLE stray (id int)")
        conn.commit()
    with pytest.raises(FirstRunError, match="no CentralBrain schema"):
        guard_before_migrate(blank_db, data_dir=tmp_path)


def test_0003_preserves_users_tokens_memberships(blank_db):
    cfg = alembic_config(blank_db)
    command.upgrade(cfg, "0002_phase5_runtime")
    with psycopg.connect(blank_db) as conn:
        conn.execute(
            "INSERT INTO users (username, token_hash, role, status, created_at, updated_at) "
            "VALUES ('legacy-sa', 'h1', 'super_admin', 'active', NOW()::text, NOW()::text), "
            "('legacy-u', 'h2', 'user', 'active', NOW()::text, NOW()::text)"
        )
        conn.execute(
            "INSERT INTO user_projects (user_id, project, scope, created_at) "
            "SELECT id, 'Acme', 'admin', NOW()::text FROM users WHERE username = 'legacy-u'"
        )
        conn.commit()
        before = conn.execute(
            "SELECT u.username, u.token_hash, u.role, u.token_expires_at, up.scope "
            "FROM users u LEFT JOIN user_projects up ON up.user_id = u.id ORDER BY u.username"
        ).fetchall()
    apply_migrations(blank_db)
    assert current_revision(blank_db) == "0014_notifications"
    with psycopg.connect(blank_db) as conn:
        after = conn.execute(
            "SELECT u.username, u.token_hash, u.role, u.token_expires_at, up.scope "
            "FROM users u LEFT JOIN user_projects up ON up.user_id = u.id ORDER BY u.username"
        ).fetchall()
        conn.execute(
            "INSERT INTO users (username, token_hash, role, status, created_at, updated_at) "
            "VALUES ('bot', 'h3', 'service', 'active', NOW()::text, NOW()::text)"
        )
        conn.commit()
    assert before == after
    with pytest.raises(Exception, match="Refusing downgrade"):
        command.downgrade(cfg, "0002_phase5_runtime")
    with psycopg.connect(blank_db) as conn:
        conn.execute("DELETE FROM users WHERE username = 'bot'")
        conn.execute("DELETE FROM notifications")
        conn.execute("DELETE FROM playbook_versions")
        conn.execute("DELETE FROM playbooks")
        conn.execute("DELETE FROM meeting_items")
        conn.execute("DELETE FROM meetings")
        conn.execute("DELETE FROM decision_citations")
        conn.execute("DELETE FROM decisions")
        conn.execute("DELETE FROM people_expertise")
        conn.execute("DELETE FROM people_projects")
        conn.execute("DELETE FROM people_teams")
        conn.execute("DELETE FROM people")
        conn.commit()
    command.downgrade(cfg, "0002_phase5_runtime")
    assert current_revision(blank_db) == "0002_phase5_runtime"
    command.upgrade(cfg, "head")
    assert current_revision(blank_db) == "0014_notifications"


# --- docker/bootstrap/bootstrap.sh against the disposable test server ------

SCRIPT = ROOT / "docker" / "bootstrap" / "bootstrap.sh"


def _need_tools():
    for tool in ("bash", "pg_dump", "pg_restore", "psql", "pg_isready"):
        if shutil.which(tool) is None:
            pytest.skip(f"{tool} not on PATH (bootstrap is proven in Docker instead)")
    if os.name == "nt":
        pytest.skip("bootstrap.sh runs in the pg16 container; proven via Docker on Windows")


def _run(url: str, tmp_path: Path, **extra: str) -> subprocess.CompletedProcess[str]:
    from urllib.parse import urlparse

    u = urlparse(url)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PGHOST": u.hostname or "127.0.0.1",
        "PGPORT": str(u.port or 5432),
        "POSTGRES_USER": u.username or "",
        "POSTGRES_PASSWORD": u.password or "",
        "POSTGRES_DB": (u.path or "/").lstrip("/"),
        "BACKUP_DIR": str(tmp_path / "backups"),
        "DATA_DIR": str(tmp_path / "data"),
        "MIGRATIONS_DIR": str(ROOT / "migrations" / "versions"),
        **extra,
    }
    return subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=300)


def test_bootstrap_script_all_cases(blank_db, tmp_path):
    _need_tools()
    password = blank_db.split(":")[2].split("@")[0]
    # C: fresh
    r = _run(blank_db, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "case C" in r.stdout
    # A: existing at 0002 -> pending -> verified dump
    command.upgrade(alembic_config(blank_db), "0002_phase5_runtime")
    with psycopg.connect(blank_db) as conn:
        conn.execute(
            "INSERT INTO users (username, token_hash, role, status, created_at, updated_at) "
            "VALUES ('boot-sa', 'hx', 'super_admin', 'active', NOW()::text, NOW()::text)"
        )
        conn.commit()
    r = _run(blank_db, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "case A: migration pending" in r.stdout
    dumps = sorted((tmp_path / "backups").glob("pre-upgrade-0002_phase5_runtime-to-0014_notifications-*.dmp"))
    assert len(dumps) == 1
    meta = json.loads(dumps[0].with_suffix(".json").read_text())
    assert meta["users"] == 1
    assert password not in r.stdout + r.stderr
    # A at head: no new dump
    apply_migrations(blank_db)
    r = _run(blank_db, tmp_path)
    assert r.returncode == 0 and "no dump needed" in r.stdout
    assert len(list((tmp_path / "backups").glob("pre-upgrade-*.dmp"))) == 1
    # D: wipe DB, marker present -> refuse
    (tmp_path / "data" / ".centralbrain-install").write_text("{}")
    with psycopg.connect(blank_db, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
    r = _run(blank_db, tmp_path)
    assert r.returncode == 1 and "case D" in r.stderr
    # B: restore latest into the empty DB, then the app migrates to head
    r = _run(blank_db, tmp_path, CENTRALBRAIN_RESTORE_FROM="latest")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "case B: restored ok" in r.stdout
    assert current_revision(blank_db) == "0002_phase5_runtime"
    apply_migrations(blank_db)
    with psycopg.connect(blank_db) as conn:
        assert conn.execute("SELECT count(*) FROM users WHERE username='boot-sa'").fetchone()[0] == 1
    # B never restores over data: with data present it is case A at head
    r = _run(blank_db, tmp_path, CENTRALBRAIN_RESTORE_FROM="latest")
    assert r.returncode == 0 and "case A" in r.stdout and "case B" not in r.stdout
    # E: stray table only
    with psycopg.connect(blank_db, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
        conn.execute("CREATE TABLE stray (id int)")
    r = _run(blank_db, tmp_path)
    assert r.returncode == 1 and "case E" in r.stderr
    # pruning keeps at most PREUPGRADE_KEEP pre-upgrade dumps
    for i in range(7):
        (tmp_path / "backups" / f"pre-upgrade-x-to-y-2000010{i}-000000.dmp").write_bytes(b"x")
    with psycopg.connect(blank_db, autocommit=True) as conn:
        conn.execute("DROP TABLE stray")
    command.upgrade(alembic_config(blank_db), "0002_phase5_runtime")
    r = _run(blank_db, tmp_path, PREUPGRADE_KEEP="5")
    assert r.returncode == 0, r.stderr
    assert len(list((tmp_path / "backups").glob("pre-upgrade-*.dmp"))) == 5
