"""Shared Postgres fixtures for CentralBrain tests.

Tests that use the ``db`` fixture need a disposable Postgres database.
Start it with ``docker compose -f docker-compose.test.yml up -d --wait`` and
set CENTRALBRAIN_TEST_DATABASE_URL
(default: user centralbrain, password change-me, database centralbrain_test
on 127.0.0.1:55432). Host port 5432 is refused. Do not point this at a live
volume. Fixtures do not read production .env files or F: drive paths, and they
use FakeEmbeddingProvider.
"""

from __future__ import annotations

import os
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest
from central_brain.db.database import Database
from central_brain.embeddings.service import (
    EmbeddingService,
    FakeEmbeddingProvider,
    set_embedding_service,
)


def _postgres_password() -> str:
    env_pw = os.environ.get("POSTGRES_PASSWORD")
    if env_pw:
        return env_pw.strip()
    return "change-me"


def _refuse_host_5432(url: str) -> str:
    """Tests must never use the host Postgres on port 5432."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    port = parsed.port if parsed.port is not None else 5432
    if host in {"127.0.0.1", "localhost", "::1", "0.0.0.0"} and int(port) == 5432:
        raise RuntimeError(
            "Tests refuse the host Postgres on port 5432. Start the disposable "
            "database with: docker compose -f docker-compose.test.yml up -d --wait "
            "(127.0.0.1:55432)."
        )
    return url


def _test_dsn() -> str:
    explicit = (
        (os.environ.get("CENTRALBRAIN_TEST_DATABASE_URL") or "").strip()
    )
    if explicit:
        return _refuse_host_5432(explicit)
    user = os.environ.get("POSTGRES_USER", "centralbrain").strip() or "centralbrain"
    password = _postgres_password()
    return (
        f"postgresql://{user}:{password}@127.0.0.1:55432/centralbrain_test"
    )


def _admin_dsn(test_dsn: str) -> str:
    """Same server credentials, database = postgres (for CREATE DATABASE)."""
    u = urlparse(test_dsn)
    return urlunparse(u._replace(path="/postgres"))


@pytest.fixture(autouse=True)
def _pre_r2_ranker_default(monkeypatch):
    """Existing tests pin the pre-3.5.0 ranker (rrf); Phase 13 tests pass ranker="r2" or unset this."""
    if "MEMORY_RANKER" not in os.environ:
        monkeypatch.setenv("MEMORY_RANKER", "rrf")
    # Pre-3.9.0 tests approve learning proposals without an eval replay; Phase 13.5 tests set "require".
    if "CENTRALBRAIN_LEARNING_REPLAY" not in os.environ:
        monkeypatch.setenv("CENTRALBRAIN_LEARNING_REPLAY", "off")


@pytest.fixture()
def admin_token() -> str:
    return "admin-token-test-xyz-12345"


@pytest.fixture()
def fake_embeddings(monkeypatch):
    monkeypatch.setenv("MEMORY_EMBEDDING_DIMENSION", "768")
    monkeypatch.setenv("MEMORY_EMBEDDING_MODEL", "fake-test-model")
    monkeypatch.setenv("MEMORY_EMBEDDING_VERSION", "1")
    svc = EmbeddingService(
        model_name="fake-test-model",
        dimension=768,
        version="1",
        provider=FakeEmbeddingProvider(768),
    )
    set_embedding_service(svc)
    yield svc
    set_embedding_service(None)


@pytest.fixture()
def db(tmp_path, admin_token, monkeypatch, fake_embeddings):
    dsn = _test_dsn()
    monkeypatch.setenv("CENTRALBRAIN_ADMIN_USER", "admin")
    monkeypatch.setenv("CENTRALBRAIN_ADMIN_TOKEN", admin_token)
    monkeypatch.setenv("CENTRALBRAIN_DATABASE_URL", dsn)
    monkeypatch.setenv("MEMORY_AUTO_CLAIMS", "false")

    db_name = urlparse(dsn).path.lstrip("/") or "centralbrain_test"
    with psycopg.connect(_admin_dsn(dsn), autocommit=True) as conn:
        row = conn.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s",
            (db_name,),
        ).fetchone()
        if not row:
            conn.execute(f'CREATE DATABASE "{db_name}"')

    with psycopg.connect(dsn, autocommit=True) as conn:
        for stmt in (
            "DROP TABLE IF EXISTS search_engine_logs CASCADE",
            "DROP TABLE IF EXISTS memory_search_logs CASCADE",
            "DROP TABLE IF EXISTS memory_llm_usage_logs CASCADE",
            "DROP TABLE IF EXISTS memory_reprocess_jobs CASCADE",
            "DROP TABLE IF EXISTS eval_run_results CASCADE",
            "DROP TABLE IF EXISTS eval_runs CASCADE",
            "DROP TABLE IF EXISTS eval_questions CASCADE",
            "DROP TABLE IF EXISTS memory_versions CASCADE",
            "DROP TABLE IF EXISTS memory_learning_policies CASCADE",
            "DROP TABLE IF EXISTS memory_learning_proposals CASCADE",
            "DROP TABLE IF EXISTS memory_learning_profiles CASCADE",
            "DROP TABLE IF EXISTS memory_experience_events CASCADE",
            "DROP TABLE IF EXISTS memory_links CASCADE",
            "DROP TABLE IF EXISTS memory_drafts CASCADE",
            "DROP TABLE IF EXISTS memory_decisions CASCADE",
            "DROP TABLE IF EXISTS module_files CASCADE",
            "DROP TABLE IF EXISTS modules CASCADE",
            "DROP TABLE IF EXISTS memories CASCADE",
            "DROP TABLE IF EXISTS memory_code_refs CASCADE",
            "DROP TABLE IF EXISTS code_file_changes CASCADE",
            "DROP TABLE IF EXISTS code_communities CASCADE",
            "DROP TABLE IF EXISTS code_edges CASCADE",
            "DROP TABLE IF EXISTS code_entities CASCADE",
            "DROP TABLE IF EXISTS code_index_runs CASCADE",
            "DROP TABLE IF EXISTS code_sources CASCADE",
            "DROP TABLE IF EXISTS notifications CASCADE",
            "DROP TABLE IF EXISTS playbook_versions CASCADE",
            "DROP TABLE IF EXISTS playbooks CASCADE",
            "DROP TABLE IF EXISTS meeting_items CASCADE",
            "DROP TABLE IF EXISTS meetings CASCADE",
            "DROP TABLE IF EXISTS decision_citations CASCADE",
            "DROP TABLE IF EXISTS decisions CASCADE",
            "DROP TABLE IF EXISTS people_expertise CASCADE",
            "DROP TABLE IF EXISTS people_projects CASCADE",
            "DROP TABLE IF EXISTS people_teams CASCADE",
            "DROP TABLE IF EXISTS people CASCADE",
            "DROP TABLE IF EXISTS client_records CASCADE",
            "DROP TABLE IF EXISTS governance_actions CASCADE",
            "DROP TABLE IF EXISTS space_policies CASCADE",
            "DROP TABLE IF EXISTS memory_sources CASCADE",
            "DROP TABLE IF EXISTS connector_items CASCADE",
            "DROP TABLE IF EXISTS connector_runs CASCADE",
            "DROP TABLE IF EXISTS connectors CASCADE",
            "DROP TABLE IF EXISTS bot_profiles CASCADE",
            "DROP TABLE IF EXISTS user_tokens CASCADE",
            "DROP TABLE IF EXISTS team_projects CASCADE",
            "DROP TABLE IF EXISTS team_members CASCADE",
            "DROP TABLE IF EXISTS teams CASCADE",
            "DROP TABLE IF EXISTS user_projects CASCADE",
            "DROP TABLE IF EXISTS projects CASCADE",
            "DROP TABLE IF EXISTS users CASCADE",
            "DROP TABLE IF EXISTS alembic_version CASCADE",
            "DROP FUNCTION IF EXISTS memories_search_vector_update() CASCADE",
            "DROP FUNCTION IF EXISTS modules_search_vector_update() CASCADE",
        ):
            conn.execute(stmt)

    from central_brain.search_engine.schema import reset_schema_flag

    reset_schema_flag()

    return Database(
        dsn,
        bootstrap=True,
        admin_token_path=tmp_path / "admin.token",
        embedding_service=fake_embeddings,
    )


@pytest.fixture()
def admin_user(db, admin_token):
    user = db.get_user_by_token(admin_token)
    assert user is not None
    return user
