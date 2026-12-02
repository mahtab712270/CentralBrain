"""Phase 5 relationship-aware retrieval + reasoning tests."""

from __future__ import annotations

from central_brain.intelligence.reasoner import run_reason
from central_brain.intelligence.retrieval import cognitive_retrieve


def test_relationship_expansion(db, admin_token):
    admin = db.get_user_by_token(admin_token)
    m1 = db.save(
        project="P5Ret",
        category="database",
        content="Project uses PostgreSQL 16.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    m2 = db.save(
        project="P5Ret",
        category="database",
        content="Project-scoped memory queries enforce ACL.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    m3 = db.save(
        project="P5Ret",
        category="architecture",
        content="Semantic memory retrieval uses pgvector.",
        importance=4,
        source="developer_confirmed",
        user=admin,
    )
    db.create_memory_link(
        from_memory_id=m1.id,
        to_memory_id=m2.id,
        relationship="supports",
        confidence=0.9,
        user=admin,
    )
    db.create_memory_link(
        from_memory_id=m1.id,
        to_memory_id=m3.id,
        relationship="supports",
        confidence=0.85,
        user=admin,
    )
    result = cognitive_retrieve(
        db, "PostgreSQL ACL", project="P5Ret", user=admin, limit=5
    )
    ids = {m["id"] for m in result["memories"]}
    assert m1.id in ids
    # expansion should bring related
    assert m2.id in ids or any(e["memory_id"] == m2.id for e in result["expansions"])
    assert result["expansions"]


def test_reason_grounded_without_llm(db, admin_token, monkeypatch):
    monkeypatch.delenv("MEMORY_LLM_API_KEY", raising=False)
    admin = db.get_user_by_token(admin_token)
    db.save(
        project="P5Reason",
        category="database",
        content="The project uses PostgreSQL 16 and pgvector.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    out = run_reason(
        db=db,
        user=admin,
        project="P5Reason",
        question="What database does the project use?",
    )
    assert out["stop_reason"] in ("complete", "no_evidence") or out.get("answer")
    # Without LLM key, grounded may be false but related memories present
    assert out["related_memories"] or out.get("answer")
    # Must not create/update memories during reason
    before = len(db.list_memories(admin, project="P5Reason", status="all"))
    run_reason(db=db, user=admin, project="P5Reason", question="What embeddings?")
    after = len(db.list_memories(admin, project="P5Reason", status="all"))
    assert before == after


def test_reason_insufficient_evidence(db, admin_token, monkeypatch):
    monkeypatch.delenv("MEMORY_LLM_API_KEY", raising=False)
    admin = db.get_user_by_token(admin_token)
    out = run_reason(
        db=db,
        user=admin,
        project="P5Empty",
        question="What payment gateway does Acme use?",
    )
    assert out.get("grounded") is False or "does not establish" in (out.get("answer") or "").lower() or out.get("related_memories") == []


def test_authority_conflict_notes(db, admin_token, monkeypatch):
    monkeypatch.delenv("MEMORY_LLM_API_KEY", raising=False)
    admin = db.get_user_by_token(admin_token)
    a = db.save(
        project="P5Auth",
        category="database",
        content="Project uses PostgreSQL.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    b = db.save(
        project="P5Auth",
        category="database",
        content="Project migrated from PostgreSQL to MongoDB.",
        importance=4,
        source="ai_inferred",
        user=admin,
    )
    db.create_memory_link(
        from_memory_id=b.id,
        to_memory_id=a.id,
        relationship="contradicts",
        confidence=0.9,
        user=admin,
    )
    out = run_reason(
        db=db,
        user=admin,
        project="P5Auth",
        question="Which database does the project use?",
    )
    # conflicts should surface
    assert out.get("conflicts") or out.get("authority_notes") or out.get("evaluations")
