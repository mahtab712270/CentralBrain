"""Phase 5 memory evaluation tests."""

from __future__ import annotations

from central_brain.intelligence.evaluation import MemoryEvaluator, freshness_score, usage_score


def test_freshness_superseded_low(db, admin_token):
    admin = db.get_user_by_token(admin_token)
    old = db.save(
        project="P5Eval",
        category="database",
        content="The project uses Ollama for local models.",
        importance=4,
        source="developer_confirmed",
        user=admin,
    )
    result = db.supersede(old.id, "The project migrated from Ollama to MLX.", user=admin)
    new_mem = db.get(int(result["new"]["id"]))
    old2 = db.get(old.id)
    assert old2 is not None and old2.status == "superseded"
    assert freshness_score(old2) < 0.3
    assert new_mem is not None
    assert freshness_score(new_mem) > freshness_score(old2)


def test_evaluate_authority_and_usage(db, admin_token):
    admin = db.get_user_by_token(admin_token)
    m = db.save(
        project="P5Eval",
        category="architecture",
        content="Persistence is PostgreSQL with pgvector.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    db.record_memory_usage([m.id], event="retrieved", user=admin)
    db.record_memory_usage([m.id], event="context", user=admin)
    m2 = db.get(m.id)
    assert m2 is not None
    assert m2.retrieval_count >= 1
    assert usage_score(m2) >= 0.1
    assert m2.retrieval_count >= 1 or m2.context_count >= 1
    ev = MemoryEvaluator(db).evaluate(m.id, user=admin)
    assert ev.authority == 40
    assert ev.importance == 5
    assert 0 <= ev.freshness <= 1
    assert 0 <= ev.consistency <= 1
    assert isinstance(ev.reasons, list) and ev.reasons


def test_consistency_conflict_link(db, admin_token):
    admin = db.get_user_by_token(admin_token)
    a = db.save(
        project="P5Eval",
        category="database",
        content="The project database is PostgreSQL.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    b = db.save(
        project="P5Eval",
        category="database",
        content="The project database is MongoDB after migration.",
        importance=4,
        source="conversation",
        user=admin,
    )
    db.create_memory_link(
        from_memory_id=b.id,
        to_memory_id=a.id,
        relationship="contradicts",
        confidence=0.9,
        source="developer_confirmed",
        user=admin,
    )
    ev = MemoryEvaluator(db).evaluate(a.id, user=admin)
    assert ev.has_conflicts
    assert ev.consistency < 1.0
    assert b.id in ev.related_conflict_ids
