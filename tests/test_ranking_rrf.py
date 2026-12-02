"""2.0 Phase 1: RRF ranker, bounded multipliers, `why`, MEMORY_RANKER flag, quality signals."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from central_brain.intelligence.evaluation import MemoryEvaluator, freshness_score
from central_brain.intelligence.ranking import (
    evidence_multiplier,
    freshness_multiplier,
    ranker_name,
    rrf_rank,
    verification_multiplier,
)
from central_brain.models import Memory

WEIGHTS = {"keyword": 0.35, "semantic": 0.40}


def _mem(mid: int, **kw) -> Memory:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    base = dict(
        id=mid,
        project="R",
        category="decision",
        content=f"memory {mid}",
        importance=3,
        confidence=0.7,
        source="conversation",
        status="active",
        created_at=now,
        updated_at=now,
        superseded_by=None,
    )
    base.update(kw)
    return Memory(**base)


@pytest.fixture()
def admin(db, admin_token):
    return db.get_user_by_token(admin_token)


def test_relevance_beats_importance_and_trust():
    # Matched by both keyword and semantic vs. only one list: relevance wins even
    # against a maximally trusted, important memory.
    relevant = _mem(1, importance=1, source="ai_inferred", confidence=0.5)
    important = _mem(2, importance=5, source="developer_confirmed", confidence=0.95, verification_status="verified")
    ranked = rrf_rank({1: relevant, 2: important}, [1], [2, 1], WEIGHTS)
    assert [m.id for m in ranked] == [1, 2]


def test_rrf_k_env(monkeypatch):
    from central_brain.intelligence.ranking import rrf_k

    monkeypatch.setenv("MEMORY_RRF_K", "20")
    assert rrf_k() == 20
    monkeypatch.setenv("MEMORY_RRF_K", "junk")
    assert rrf_k() == 60


def test_importance_is_only_tie_break():
    a = _mem(1, importance=2)
    b = _mem(2, importance=5)
    # Identical ranks in both lists are impossible; swap positions so fusion ties.
    ranked = rrf_rank({1: a, 2: b}, [1, 2], [2, 1], {"keyword": 0.5, "semantic": 0.5})
    assert ranked[0].id == 2


def test_multipliers_bounded_and_ordered():
    assert verification_multiplier(_mem(1, verification_status="verified")) == 1.0
    assert verification_multiplier(_mem(1, verification_status="disputed")) == 0.85
    weak = evidence_multiplier(_mem(1, source="ai_inferred", confidence=0.5))
    strong = evidence_multiplier(
        _mem(2, evidence=[{"kind": "repo_config", "ref": "a"}], confidence=0.9)
    )
    assert 0.8 <= weak < strong <= 1.0
    old = (datetime.now(timezone.utc) - timedelta(days=365)).strftime("%Y-%m-%dT%H:%M:%SZ")
    volatile = freshness_multiplier(_mem(1, updated_at=old, stability="volatile"))
    stable = freshness_multiplier(_mem(2, updated_at=old, stability="stable"))
    assert 0.7 <= volatile < stable <= 1.0


def test_disputed_demoted_at_equal_relevance():
    a = _mem(1, verification_status="disputed")
    b = _mem(2, verification_status="verified")
    ranked = rrf_rank({1: a, 2: b}, [1, 2], [2, 1], {"keyword": 0.5, "semantic": 0.5})
    assert ranked[0].id == 2


def test_why_payload():
    ranked = rrf_rank({1: _mem(1, scope="new services")}, [1], [], WEIGHTS)
    why = ranked[0].why
    assert why["ranker"] == "rrf"
    assert why["keyword_rank"] == 1 and why["semantic_rank"] is None
    assert set(why["multipliers"]) == {"verification", "evidence", "freshness"}
    assert any("scope: new services" in r for r in why["reasons"])
    assert "why" in ranked[0].to_dict()
    assert "why" not in _mem(9).to_dict()


def test_ranker_flag(monkeypatch):
    monkeypatch.delenv("MEMORY_RANKER", raising=False)
    assert ranker_name() == "r2"  # 3.5.0 default (Retrieval 2)
    monkeypatch.setenv("MEMORY_RANKER", "legacy")
    assert ranker_name() == "legacy"
    assert ranker_name("rrf") == "rrf"
    monkeypatch.setenv("MEMORY_RANKER", "bogus")
    assert ranker_name() == "r2"


def test_db_search_why_and_legacy_override(db, admin, monkeypatch):
    db.save(project="Rank", category="api", content="Orders API paginates with cursor tokens.", user=admin)
    db.save(project="Rank", category="api", content="Invoices API returns ISO dates.", user=admin)
    hits = db.search("orders api paginates", project="Rank", user=admin)
    assert hits[0].why["ranker"] == "rrf"
    legacy = db.search("orders api paginates", project="Rank", user=admin, ranker="legacy")
    assert legacy[0].why["ranker"] == "legacy"
    monkeypatch.setenv("MEMORY_RANKER", "legacy")
    assert db.search("orders api paginates", project="Rank", user=admin)[0].why["ranker"] == "legacy"
    kw = db.search("orders", project="Rank", user=admin, mode="keyword")
    assert kw[0].why["ranker"] == "keyword"


def test_evaluation_quality_signals(db, admin):
    strong = db.save(
        project="Quality",
        category="database",
        content="Primary DB is PostgreSQL 16.",
        source="developer_confirmed",
        evidence=[{"kind": "repo_config", "ref": "docker-compose.yml"}],
        stability="stable",
        user=admin,
    )
    weak = db.save(project="Quality", category="database", content="Maybe Redis for sessions.", source="ai_inferred", user=admin)
    ev = MemoryEvaluator(db)
    rs = ev.evaluate(strong.id, user=admin)
    rw = ev.evaluate(weak.id, user=admin)
    assert rs.evidence_strength > 0 and rw.evidence_strength == 0
    assert rs.stability == "stable" and rs.verification_status == "verified"
    assert 0 < rw.quality < rs.quality <= 1
    assert "quality" in rs.to_dict()


def test_freshness_uses_stability():
    old = (datetime.now(timezone.utc) - timedelta(days=120)).strftime("%Y-%m-%dT%H:%M:%SZ")
    v = freshness_score(_mem(1, updated_at=old, stability="volatile"))
    s = freshness_score(_mem(2, updated_at=old, stability="stable"))
    assert v < 0.1 < 0.8 < s
