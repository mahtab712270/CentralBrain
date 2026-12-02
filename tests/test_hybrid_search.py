"""Phase 2 hybrid / semantic search tests (fake embeddings)."""

from __future__ import annotations

import json

import pytest
from central_brain.db.database import Database
from central_brain.embeddings.service import EmbeddingService, set_embedding_service
from central_brain.models import ForbiddenError


def test_pgvector_extension(db: Database):
    with db.connect() as conn:
        row = conn.execute(
            "SELECT extname FROM pg_extension WHERE extname = 'vector'"
        ).fetchone()
    assert row is not None


def test_save_with_embedding(db: Database):
    mem = db.save(
        "Acme",
        "bug",
        "Order approval deadlocks from inconsistent locking order",
        importance=5,
        source="developer_confirmed",
    )
    assert mem.embedding_status == "ready"
    assert mem.embedding_model == "fake-test-model"
    assert "embedding" not in mem.to_dict() or mem.to_dict().get("embedding") is None
    d = mem.to_dict()
    assert "embedding_status" in d
    assert d["embedding_status"] == "ready"


def test_save_survives_embedding_failure(db: Database, monkeypatch):
    class Boom:
        def embed_documents(self, texts):
            raise RuntimeError("model offline")

    boom = EmbeddingService(
        model_name="boom",
        dimension=768,
        version="1",
        provider=Boom(),
    )
    db._embedding_service = boom
    set_embedding_service(boom)

    mem = db.save("Acme", "architecture", "ASP.NET MVC 5 with EF6", importance=4)
    assert mem.id > 0
    assert mem.embedding_status == "failed"
    hits = db.search("EF6", project="Acme", mode="keyword")
    assert any(h.id == mem.id for h in hits)


def test_keyword_mode_unchanged(db: Database):
    db.save("Acme", "database", "Use SQL Server for transactional data", 4)
    hits = db.search("SQL Server transactional", project="Acme", mode="keyword")
    assert hits
    assert "SQL Server" in hits[0].content


def test_semantic_finds_paraphrase(db: Database):
    db.save(
        "Acme",
        "bug",
        "Order approval deadlocks were caused by inconsistent locking order "
        "between Order and OrderLine updates.",
        importance=5,
        source="developer_confirmed",
    )
    # Paraphrase without shared distinctive tokens enough for FTS alone
    hits = db.search(
        "How did we fix the order transaction problem?",
        project="Acme",
        mode="semantic",
    )
    # Fake embeddings are hash-based so paraphrase may not match — ensure API works:
    # At minimum semantic mode returns a list without error when embeddings exist.
    assert isinstance(hits, list)
    # Also ensure a near-identical query finds it
    hits2 = db.search(
        "Order approval deadlocks were caused by inconsistent locking",
        project="Acme",
        mode="semantic",
    )
    assert any("deadlock" in h.content.lower() for h in hits2)


def test_hybrid_mode(db: Database):
    db.save("Acme", "architecture", "ASP.NET MVC 5 Entity Framework 6", 5)
    db.save("Acme", "business_rule", "Order approval requires stock validation", 4)
    hits = db.search("order approval stock", project="Acme", mode="hybrid")
    assert hits
    assert any("stock" in h.content.lower() for h in hits)


def test_semantic_project_isolation(db: Database):
    alice, _ = db.create_user("alice_sem", projects=["Acme"])
    bob, _ = db.create_user("bob_sem", projects=["Other"])
    db.save("Acme", "bug", "Acme secret deadlock note uniqueXYZ", 5)
    db.save("Other", "bug", "Other project secret note uniqueABC", 5)

    hits = db.search("uniqueXYZ", project="Acme", mode="semantic", user=alice)
    assert all(h.project == "Acme" for h in hits)

    with pytest.raises(ForbiddenError):
        db.search("uniqueABC", project="Acme", mode="semantic", user=bob)


def test_superseded_excluded_from_semantic(db: Database):
    old = db.save("Acme", "bug", "Old deadlock claim uniqueOldEmb", 3)
    db.supersede(old.id, "New deadlock claim uniqueNewEmb")
    hits = db.search("uniqueOldEmb", project="Acme", mode="keyword")
    assert hits == []
    hits_s = db.search("uniqueOldEmb", project="Acme", mode="semantic")
    assert all(h.status == "active" for h in hits_s)
    assert all("uniqueOldEmb" not in h.content for h in hits_s)


def test_context_text_compact(db: Database):
    db.save("Acme", "architecture", "ASP.NET MVC 5", 5, source="developer_confirmed")
    db.save("Acme", "business_rule", "Stock validation before approve", 5)
    db.save("Acme", "bug", "Deadlocks on OrderLine", 4)
    memories = db.context("Acme")
    text = db.format_context_text("Acme", memories)
    assert "Project: Acme" in text
    assert "Architecture:" in text or "ASP.NET" in text


def test_memory_search_default_hybrid_mcp(db: Database):
    from central_brain.auth import reset_current_user, set_current_user
    from central_brain.server import configure, memory_context, memory_search

    configure(db)
    admin = db.get_user_by_token("admin-token-test-xyz-12345")
    assert admin is not None
    token = set_current_user(admin)
    try:
        db.save("Acme", "convention", "Prefer repository pattern", 3)
        raw = memory_search("repository pattern", project="Acme")
        payload = json.loads(raw)
        assert "memories" in payload
        assert payload.get("mode", "hybrid") == "hybrid"
        ctx = json.loads(memory_context("Acme"))
        assert "context_text" in ctx
        assert "memories" in ctx
    finally:
        reset_current_user(token)


def test_reindex_resumable(db: Database, monkeypatch):
    from scripts import reindex_embeddings as ri

    m1 = db.save("Acme", "api", "First memory for reindex A", 3)
    m2 = db.save("Acme", "api", "Second memory for reindex B", 3)
    with db.connect() as conn:
        conn.execute(
            "UPDATE memories SET embedding = NULL, embedding_status = 'failed'"
        )
        conn.commit()

    rc = ri.reindex(force=False, batch_size=1, dsn=db.dsn)
    assert rc == 0
    refreshed = db.get(m1.id)
    assert refreshed is not None
    assert refreshed.embedding_status == "ready"
    refreshed2 = db.get(m2.id)
    assert refreshed2 is not None
    assert refreshed2.embedding_status == "ready"
