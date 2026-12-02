"""Database-level tests for CentralBrain."""

from __future__ import annotations

import pytest
from central_brain.db.database import Database
from central_brain.models import ValidationError, contains_secrets


def test_save_and_get(db: Database):
    mem = db.save(
        project="Acme",
        category="architecture",
        content="Acme uses SQL Server as the primary database.",
        importance=5,
        source="developer_confirmed",
    )
    assert mem.id > 0
    assert mem.project == "Acme"
    assert mem.confidence == 0.95
    assert mem.status == "active"
    assert mem.created_at
    fetched = db.get(mem.id)
    assert fetched is not None
    assert fetched.content == mem.content


def test_search_fts(db: Database):
    db.save("Acme", "api", "REST endpoints live under /api/v1", 4, "project_file")
    db.save("Acme", "bug", "NullReference in order sync fixed by null check", 3)
    hits = db.search("order sync", project="Acme")
    assert len(hits) >= 1
    assert any("order sync" in h.content.lower() for h in hits)


def test_project_isolation(db: Database):
    db.save("Acme", "convention", "Use PascalCase for C# types", 4)
    db.save("Other", "convention", "Use snake_case for Python", 4)
    hits = db.search("PascalCase", project="Acme", mode="hybrid")
    assert all(h.project == "Acme" for h in hits)
    # Keyword mode: exact FTS isolation (no cross-project bleed)
    assert db.search("PascalCase", project="Other", mode="keyword") == []
    # Hybrid/semantic still respect project ACL
    assert all(
        h.project == "Other"
        for h in db.search("PascalCase", project="Other", mode="semantic")
    )


def test_update_memory(db: Database):
    mem = db.save("Acme", "decision", "Use JWT for auth", 3)
    updated = db.update(mem.id, content="Use JWT with refresh tokens", importance=5)
    assert updated.content.startswith("Use JWT with refresh")
    assert updated.importance == 5
    assert updated.status == "active"


def test_supersede_memory(db: Database):
    old = db.save("Acme", "architecture", "Monolith deploy only", 4)
    result = db.supersede(old.id, "Modular monolith with clear boundaries")
    assert result["old"]["status"] == "superseded"
    assert result["old"]["superseded_by"] == result["new"]["id"]
    assert result["new"]["status"] == "active"
    assert result["new"]["project"] == "Acme"


def test_delete_memory(db: Database):
    mem = db.save("Acme", "preference", "Prefer explicit transactions", 2)
    assert db.delete(mem.id) is True
    assert db.get(mem.id) is None
    assert db.delete(mem.id) is False


def test_exclude_superseded_from_search_and_context(db: Database):
    old = db.save("Acme", "database", "Use SQLite for cache", 5)
    db.supersede(old.id, "Use Redis for cache")
    ctx = db.context("Acme")
    assert all(m.status == "active" for m in ctx)
    assert all("Redis" in m.content for m in ctx if "cache" in m.content.lower())
    hits = db.search("SQLite cache", project="Acme")
    assert all(h.status == "active" for h in hits)
    assert not any(h.id == old.id for h in hits)


def test_context_compact_and_ranked(db: Database):
    for i in range(15):
        db.save(
            "Acme",
            "workflow",
            f"Workflow note number {i}",
            importance=(i % 5) + 1,
        )
    ctx = db.context("Acme")
    assert len(ctx) == 12
    importances = [m.importance for m in ctx]
    assert importances == sorted(importances, reverse=True)


def test_secret_rejection(db: Database):
    assert contains_secrets("password=supersecret")
    assert contains_secrets("api_key: abc123xyz")
    assert contains_secrets("-----BEGIN RSA PRIVATE KEY-----")
    with pytest.raises(ValidationError):
        db.save("Acme", "infrastructure", "DB password=hunter2", 3)
    with pytest.raises(ValidationError):
        db.save("Acme", "api", "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abc", 3)


def test_invalid_category(db: Database):
    with pytest.raises(ValidationError):
        db.save("Acme", "random", "Nope", 3)
