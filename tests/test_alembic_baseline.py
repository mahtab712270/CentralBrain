"""No-DB checks for the Alembic baseline revision."""

from __future__ import annotations

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parents[1]


def _script() -> ScriptDirectory:
    return ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))


def test_baseline_is_single_head() -> None:
    script = _script()
    assert len(script.get_heads()) == 1
    assert script.get_base() == "0001_baseline"
    rev = script.get_revision("0001_baseline")
    assert rev.down_revision is None
    head = script.get_revision(script.get_heads()[0])
    assert head is not None


def test_baseline_sql_covers_current_schema() -> None:
    """The frozen baseline must include the effective current schema."""
    path = ROOT / "migrations" / "versions" / "0001_baseline.py"
    text = path.read_text(encoding="utf-8")
    required = (
        "CREATE EXTENSION IF NOT EXISTS vector",
        "CREATE TABLE memories",
        "CREATE TABLE users",
        "CREATE TABLE user_projects",
        "CREATE TABLE projects",
        "CREATE TABLE modules",
        "CREATE TABLE module_files",
        "CREATE TABLE memory_decisions",
        "CREATE TABLE memory_drafts",
        "CREATE TABLE memory_links",
        "CREATE TABLE memory_experience_events",
        "CREATE TABLE memory_learning_profiles",
        "CREATE TABLE memory_learning_proposals",
        "CREATE TABLE memory_learning_policies",
        "CREATE TABLE memory_search_logs",
        "CREATE TABLE memory_llm_usage_logs",
        "CREATE TABLE memory_versions",
        "CREATE TABLE eval_questions",
        "CREATE TABLE eval_runs",
        "CREATE TABLE eval_run_results",
        "CREATE TABLE memory_reprocess_jobs",
        "CREATE TABLE search_engine_logs",
        "ADD COLUMN embedding vector(768)",
        "ADD COLUMN pending_only BOOLEAN NOT NULL DEFAULT FALSE",
        "ADD COLUMN quality REAL",
        "CREATE UNIQUE INDEX uq_reprocess_jobs_active",
        "CREATE INDEX idx_memory_links_status",
        "memories_search_vector_update",
        "modules_search_vector_update",
    )
    missing = [item for item in required if item not in text]
    assert missing == []
