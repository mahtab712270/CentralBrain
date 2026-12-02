"""Context pruning: memory_context response budget/focus/detail + memory_prune store pruning."""

from __future__ import annotations

import json

import pytest
from central_brain.db.database import Database
from central_brain.intelligence.context_pack import (
    build_context_base,
    prune_for_budget,
)
from central_brain.intelligence.pruner import apply_prune, plan_prune, prune_project
from central_brain.models import ValidationError

OLD_TS = "2020-01-01T00:00:00+00:00"


@pytest.fixture()
def admin(db, admin_token):
    return db.get_user_by_token(admin_token)


@pytest.fixture(autouse=True)
def _no_llm(monkeypatch):
    monkeypatch.delenv("MEMORY_LLM_API_KEY", raising=False)
    monkeypatch.setenv("MEMORY_AI_CONTEXT_COMPRESS", "false")
    monkeypatch.setenv("MEMORY_AI_QUERY_REWRITE", "false")
    monkeypatch.setenv("MEMORY_AUTO_ENRICH", "false")
    monkeypatch.setenv("MEMORY_AUTO_REASON_ON_SEARCH", "false")


def _age(db: Database, memory_id: int, ts: str = OLD_TS) -> None:
    with db.connect() as conn:
        conn.execute(
            "UPDATE memories SET updated_at = %s, created_at = %s WHERE id = %s",
            (ts, ts, memory_id),
        )
        conn.commit()


def _snapshot(db: Database, project: str) -> list[tuple]:
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT id, content, status, importance, source, confidence, updated_at,
                   embedding_content_hash, context_count, retrieval_count
            FROM memories WHERE project = %s ORDER BY id
            """,
            (project,),
        ).fetchall()
        links = conn.execute(
            "SELECT id, from_memory_id, to_memory_id, relationship FROM memory_links "
            "WHERE project = %s ORDER BY id",
            (project,),
        ).fetchall()
    return [tuple(r.values()) for r in rows] + [tuple(r.values()) for r in links]


def _decisions(db: Database, memory_id: int) -> list[dict]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM memory_decisions WHERE existing_memory_id = %s AND action = 'ARCHIVE'",
            (memory_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def _call_mcp(db: Database, admin, fn, *args, **kwargs) -> dict:
    from central_brain.auth import reset_current_user, set_current_user
    from central_brain.server import configure

    configure(db)
    token = set_current_user(admin)
    try:
        return json.loads(fn(*args, **kwargs))
    finally:
        reset_current_user(token)


# --- Part A: response pruning -------------------------------------------------


def test_prune_for_budget_keeps_top_ranked_and_reports_omitted(db, admin):
    for i in range(10):
        db.save("Prune", "convention", f"Convention {i}: " + ("x" * 400), 3, user=admin)
    ranked = db.context("Prune", user=admin)
    kept, omitted = prune_for_budget(ranked, token_budget=200, max_chars_per_item=300)
    assert kept and omitted
    assert [m.id for m in kept] == [m.id for m in ranked[: len(kept)]]
    assert omitted == [m.id for m in ranked[len(kept) :]]
    assert all(len(m.content) <= 300 for m in kept)
    # originals are untouched
    assert all(len(m.content) > 300 for m in ranked)


def test_focus_query_boosts_matches(db, admin):
    db.save("Focus", "architecture", "Hexagonal architecture with ports", 5, user=admin)
    db.save("Focus", "decision", "Chose Postgres over MySQL", 5, user=admin)
    target = db.save(
        "Focus", "preference", "Kafka consumer retries use exponential backoff", 1, user=admin
    )
    baseline = db.context("Focus", user=admin)
    assert baseline[0].id != target.id
    focused = db.context("Focus", user=admin, focus_query="kafka consumer retries backoff")
    assert focused[0].id == target.id
    assert {m.id for m in focused} == {m.id for m in baseline}


def test_compact_vs_full_detail(db, admin):
    long = "Service layer owns transactions. " * 30
    db.save("Detail", "architecture", long, 5, user=admin)
    mems = db.context("Detail", user=admin)

    compact, _ = build_context_base("Detail", mems, detail="compact")
    row = compact["memories"][0]
    assert set(row) == {"id", "category", "importance", "source", "content"}
    assert len(row["content"]) <= 300
    assert compact["context_pack"]["detail"] == "compact"
    assert "omitted_ids" in compact["context_pack"]
    assert compact["context_pack"]["approx_tokens"] > 0

    full, _ = build_context_base("Detail", mems, detail="full")
    assert full["memories"][0]["content"] == mems[0].content
    assert len(full["memories"][0]["content"]) > 300
    assert "created_at" in full["memories"][0]
    assert full["context_pack"]["pruned"] is False

    with pytest.raises(ValidationError):
        build_context_base("Detail", mems, detail="huge")


def test_memory_context_mcp_is_read_only(db, admin):
    from central_brain.server import memory_context

    a = db.save("ReadOnly", "architecture", "Clean architecture. " * 40, 5, user=admin)
    b = db.save("ReadOnly", "bug", "Deadlock on OrderLine under load", 3, user=admin)
    db.create_memory_link(
        from_memory_id=a.id, to_memory_id=b.id, relationship="related_to", user=admin
    )
    before = _snapshot(db, "ReadOnly")

    compact = _call_mcp(db, admin, memory_context, "ReadOnly", focus_query="deadlock")
    full = _call_mcp(db, admin, memory_context, "ReadOnly", detail="full")

    assert compact["memories"][0]["id"] == b.id
    assert compact["context_pack"]["detail"] == "compact"
    assert full["context_pack"]["detail"] == "full"
    assert any(m["content"] == a.content for m in full["memories"])
    assert _snapshot(db, "ReadOnly") == before


def test_llm_compress_runs_on_kept_set_and_keeps_omitted(db, admin, monkeypatch):
    from central_brain.intelligence.context_pack import FakeContextCompressor
    from central_brain.intelligence.enrich import enrich_context_payload

    monkeypatch.setenv("MEMORY_LLM_API_KEY", "test-key")
    monkeypatch.setenv("MEMORY_AI_CONTEXT_COMPRESS", "true")
    for i in range(10):
        db.save("PackLlm", "convention", f"Rule {i}: " + ("y" * 400), 3, user=admin)
    mems = db.context("PackLlm", user=admin)
    base, kept = build_context_base("PackLlm", mems, detail="compact", token_budget=200)
    omitted = base["context_pack"]["omitted_ids"]
    assert omitted

    fake = FakeContextCompressor()
    out = enrich_context_payload(db, kept, admin, base=base, compressor=fake)
    assert fake.calls[0]["n"] == len(kept)
    assert out["context_pack"]["llm_compressed"] is True
    assert out["context_pack"]["detail"] == "compact"
    assert set(omitted) <= set(out["context_pack"]["omitted_ids"])


# --- Part B: store pruning ----------------------------------------------------


def _seed_prune_project(db, admin):
    stale = db.save("Store", "workflow", "Run the legacy deploy script", 3, user=admin)
    low = db.save("Store", "preference", "Tabs in old YAML files", 1, user=admin)
    confirmed = db.save(
        "Store", "workflow", "Old confirmed rule", 2, source="developer_confirmed", user=admin
    )
    important = db.save("Store", "architecture", "Old but critical rule", 5, user=admin)
    fresh = db.save("Store", "convention", "Use ruff for linting", 3, user=admin)
    for m in (stale, confirmed, important):
        _age(db, m.id)
    return {
        "stale": stale,
        "low": low,
        "confirmed": confirmed,
        "important": important,
        "fresh": fresh,
    }


def test_prune_dry_run_makes_no_changes(db, admin):
    from central_brain.server import memory_prune

    m = _seed_prune_project(db, admin)
    before = _snapshot(db, "Store")
    out = _call_mcp(db, admin, memory_prune, "Store")
    assert out["dry_run"] is True
    ids = {c["memory_id"] for c in out["candidates"]}
    assert m["stale"].id in ids
    assert m["low"].id in ids
    assert m["fresh"].id not in ids
    assert m["confirmed"].id not in ids
    assert m["important"].id not in ids
    assert set(out["protected_ids"]) >= {m["confirmed"].id, m["important"].id}
    assert "applied" not in out
    assert _snapshot(db, "Store") == before


def test_prune_apply_archives_only_allowed_rows(db, admin):
    m = _seed_prune_project(db, admin)
    link = db.create_memory_link(
        from_memory_id=m["stale"].id,
        to_memory_id=m["fresh"].id,
        relationship="related_to",
        user=admin,
    )
    out = prune_project(db, "Store", user=admin, dry_run=False)
    archived = set(out["applied"]["archived_ids"])
    assert archived == {m["stale"].id, m["low"].id}

    for key in ("confirmed", "important", "fresh"):
        assert db.get(m[key].id).status == "active"

    # never deletes / never edits content, importance or links
    row = db.get(m["stale"].id)
    assert row is not None
    assert row.status == "archived"
    assert row.content == m["stale"].content
    assert row.importance == m["stale"].importance
    assert row.embedding_content_hash == m["stale"].embedding_content_hash
    links = db.list_memory_links(memory_id=m["stale"].id, user=admin)
    assert [lk.id for lk in links] == [link.id]

    # archived rows leave context
    assert all(x.id not in archived for x in db.context("Store", user=admin))


def test_apply_prune_rechecks_protected_ids(db, admin):
    m = _seed_prune_project(db, admin)
    out = apply_prune(
        db,
        [
            {"memory_id": m["confirmed"].id, "reasons": ["forced"]},
            {"memory_id": m["important"].id, "reasons": ["forced"]},
        ],
        user=admin,
    )
    assert out["archived_ids"] == []
    assert {s["reason"] for s in out["skipped"]} == {"protected"}
    assert db.get(m["confirmed"].id).status == "active"
    assert db.get(m["important"].id).status == "active"


def test_archive_is_audited_and_restorable(db, admin):
    from central_brain.server import memory_update

    m = _seed_prune_project(db, admin)
    plan = plan_prune(db, "Store", user=admin)
    stale_cand = [c for c in plan["candidates"] if c["memory_id"] == m["stale"].id]
    apply_prune(db, stale_cand, user=admin)

    decisions = _decisions(db, m["stale"].id)
    assert len(decisions) == 1
    assert decisions[0]["resulting_memory_id"] == m["stale"].id
    assert "stale" in decisions[0]["reason"]
    assert decisions[0]["user_id"] == admin.id

    restored = _call_mcp(db, admin, memory_update, m["stale"].id, status="active")
    assert restored["status"] == "active"
    assert restored["content"] == m["stale"].content
    assert any(x.id == m["stale"].id for x in db.context("Store", user=admin))
