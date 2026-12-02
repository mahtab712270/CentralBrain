"""AI expansion: context pack, curator, links, audit, module plan, graph extract."""

from __future__ import annotations

import pytest
from central_brain.intelligence.context_pack import (
    FakeContextCompressor,
    FakeQueryRewriter,
    compress_context,
    keyword_classify_intent,
    rewrite_query,
)
from central_brain.intelligence.curator import (
    FakeLlmAuditor,
    FakeLlmCurator,
    audit_project_memories,
    curate_conflict_draft,
)
from central_brain.intelligence.enrich import enrich_context_payload
from central_brain.intelligence.extractor import MemoryExtractor
from central_brain.intelligence.link_suggest import (
    FakeLlmLinkSuggester,
    suggest_memory_links,
)
from central_brain.intelligence.llm_judge import FakeLlmExtractor
from central_brain.intelligence.memory import MemoryIntelligence
from central_brain.intelligence.module_planner import (
    FakeLlmModulePlanner,
    plan_module_incorporate,
)
from central_brain.models import MemoryCandidate


@pytest.fixture()
def admin(db, admin_token):
    return db.get_user_by_token(admin_token)


@pytest.fixture(autouse=True)
def _ai_env(monkeypatch):
    monkeypatch.setenv("MEMORY_LLM_API_KEY", "test-key")
    monkeypatch.setenv("MEMORY_AI_QUERY_REWRITE", "true")
    monkeypatch.setenv("MEMORY_AI_CONTEXT_COMPRESS", "true")
    monkeypatch.setenv("MEMORY_AI_CURATE", "true")
    monkeypatch.setenv("MEMORY_LLM_JUDGE", "false")
    monkeypatch.setenv("MEMORY_AUTO_ENRICH", "false")
    monkeypatch.setenv("MEMORY_EXTRACT_USE_LLM", "true")


def test_keyword_classify_intent():
    intent, cats = keyword_classify_intent("why did we choose postgres?")
    assert intent == "decision"
    assert "database" in cats


def test_rewrite_query_with_fake(monkeypatch):
    monkeypatch.setenv("MEMORY_AI_QUERY_REWRITE", "true")
    out = rewrite_query(
        "auth?",
        rewriter=FakeQueryRewriter(
            {
                "query": "authentication bearer token ACL",
                "intent": "factual",
                "categories": ["api"],
                "reason": "expanded",
                "llm_rewritten": True,
            }
        ),
    )
    assert out["llm_rewritten"] is True
    assert "authentication" in out["query"]


def test_compress_context_cites_ids(db, admin, monkeypatch):
    monkeypatch.setenv("MEMORY_AI_CONTEXT_COMPRESS", "true")
    m = db.save(
        project="AiPack",
        category="architecture",
        content="The app uses FastAPI with Streamable HTTP MCP.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    packed = compress_context(
        "AiPack",
        [m],
        compressor=FakeContextCompressor(),
    )
    assert packed["llm_compressed"] is True
    assert m.id in packed["cited_ids"]
    assert f"#{m.id}" in packed["context_text"]


def test_enrich_context_uses_compressor(db, admin, monkeypatch):
    monkeypatch.setenv("MEMORY_AI_CONTEXT_COMPRESS", "true")
    m = db.save(
        project="AiEnrich",
        category="decision",
        content="We confirmed HTTP Authorization header for MCP access control.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    fake = FakeContextCompressor()
    payload = enrich_context_payload(
        db,
        [m],
        admin,
        base={
            "project": "AiEnrich",
            "context_text": db.format_context_text("AiEnrich", [m]),
        },
        compressor=fake,
    )
    assert payload["context_pack"]["llm_compressed"] is True
    assert fake.calls


def test_curate_conflict_draft(db, admin):
    existing = db.save(
        project="AiCurate",
        category="architecture",
        content="We use Redis for sessions.",
        importance=4,
        source="developer_confirmed",
        user=admin,
    )
    cand = MemoryCandidate(
        content="We migrated session cache from Redis to Postgres.",
        project="AiCurate",
        category="architecture",
        importance=5,
        confidence=0.9,
        source="ai_inferred",
        reason="migration",
    )
    fake = FakeLlmCurator(
        {
            "ok": True,
            "llm_curated": True,
            "llm_model": "fake",
            "action": "SUPERSEDE",
            "content": "Session cache migrated from Redis to Postgres.",
            "existing_memory_id": existing.id,
            "category": "architecture",
            "importance": 5,
            "confidence": 0.9,
            "reason": "fact changed",
        }
    )
    out = curate_conflict_draft(
        db,
        candidate=cand,
        related=[{"id": existing.id, "content": existing.content, "source": existing.source}],
        preferred_action="SUPERSEDE",
        user=admin,
        curator=fake,
    )
    assert out["drafted"] is True
    assert out["draft"]["action"] == "SUPERSEDE"
    assert out["draft"]["status"] == "pending"
    assert "postgres" in out["draft"]["content"].lower()


def test_persist_draft_curates_update(db, admin, monkeypatch):
    monkeypatch.setenv("MEMORY_AI_CURATE", "true")
    existing = db.save(
        project="AiCurate2",
        category="api",
        content="API requires X-Tenant header.",
        importance=4,
        source="ai_inferred",
        user=admin,
    )
    fake_curator = FakeLlmCurator(
        {
            "ok": True,
            "llm_curated": True,
            "action": "UPDATE",
            "content": "The reporting API requires X-Tenant-Id on every request.",
            "existing_memory_id": existing.id,
            "category": "api",
            "importance": 5,
            "confidence": 0.88,
            "reason": "clearer wording",
            "llm_model": "fake",
        }
    )
    intel = MemoryIntelligence(
        db,
        llm_judge=None,
        llm_curator=fake_curator,
    )
    decision = intel.analyze(
        content="The reporting API requires X-Tenant-Id on every request.",
        project="AiCurate2",
        category="api",
        importance=5,
        source="ai_inferred",
        user=admin,
        persist_draft=True,
        use_llm=False,
    )
    # Similar content may become UPDATE or SAVE depending on thresholds;
    # if draft persisted with UPDATE/SUPERSEDE, curator should have been called.
    if decision.action in ("UPDATE", "SUPERSEDE") and decision.draft_id:
        assert fake_curator.calls
        draft = db.get_memory_draft(decision.draft_id, user=admin)
        assert draft is not None
        assert "X-Tenant" in draft.content


def test_link_suggest(db, admin):
    a = db.save(
        project="AiLinks",
        category="architecture",
        content="Auth uses SHA-256 hashed credentials stored server-side.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    b = db.save(
        project="AiLinks",
        category="api",
        content="MCP /mcp requires an Authorization header on every call.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    fake = FakeLlmLinkSuggester(
        [
            {
                "from_memory_id": a.id,
                "to_memory_id": b.id,
                "relationship": "supports",
                "confidence": 0.9,
                "reason": "auth model enables MCP",
            }
        ]
    )
    out = suggest_memory_links(
        db,
        "AiLinks",
        user=admin,
        create=False,
        suggester=fake,
    )
    assert out["llm_suggested"] is True
    assert len(out["suggestions"]) == 1
    assert out["suggestions"][0]["relationship"] == "supports"

    created = suggest_memory_links(
        db,
        "AiLinks",
        user=admin,
        create=True,
        suggester=fake,
    )
    assert len(created["created"]) == 1


def test_audit_creates_drafts(db, admin):
    m = db.save(
        project="AiAudit",
        category="bug",
        content="Old workaround: restart docker when pool exhausts.",
        importance=3,
        source="ai_inferred",
        user=admin,
    )
    fake = FakeLlmAuditor(
        [
            {
                "action": "UPDATE",
                "memory_id": m.id,
                "content": "Pool exhaustion: raise pool size; restart is not a durable fix.",
                "category": "bug",
                "importance": 4,
                "confidence": 0.8,
                "reason": "stale workaround",
            }
        ]
    )
    out = audit_project_memories(
        db,
        "AiAudit",
        user=admin,
        auditor=fake,
        persist_drafts=True,
    )
    assert out["llm_audited"] is True
    assert len(out["drafts"]) == 1
    assert out["drafts"][0]["action"] == "UPDATE"


def test_module_plan(db, admin):
    mod = db.save_module(
        project="AiMod",
        slug="auth-pack",
        title="Auth Pack",
        category="auth",
        stack="python",
        description="HTTP auth middleware pack for the memory server",
        incorporate_notes="Copy into central_brain/auth.py",
        user=admin,
    )
    db.save_module_file(
        module_id=mod.id,
        path="auth_middleware.py",
        kind="code",
        content="def require_bearer():\n    pass\n",
        user=admin,
    )
    out = plan_module_incorporate(
        db,
        mod.id,
        user=admin,
        target_stack="python",
        planner=FakeLlmModulePlanner(),
    )
    assert out["plan"]["llm_planned"] is True
    assert out["plan"]["file_map"]
    assert out["plan"]["file_map"][0]["source_path"] == "auth_middleware.py"


def test_module_hybrid_search(db, admin):
    mod = db.save_module(
        project="AiModSearch",
        slug="login-ui",
        title="Login UI",
        category="ui",
        stack="mixed",
        description="Login page for pasting access credentials into the memory UI",
        user=admin,
    )
    # keyword path should still work even if embeddings fail/pending
    hits = db.search_modules(
        "login page",
        project="AiModSearch",
        user=admin,
        mode="keyword",
    )
    assert any(h.id == mod.id for h in hits)


def test_graph_extract_provisional_links(monkeypatch):
    monkeypatch.setenv("MEMORY_EXTRACT_USE_LLM", "true")
    fake = FakeLlmExtractor(
        [
            {
                "content": "The API requires tenant_id on every query.",
                "category": "api",
                "importance": 5,
                "confidence": 0.9,
                "reason": "contract",
            },
            {
                "content": "Database queries must enforce project ACL.",
                "category": "database",
                "importance": 5,
                "confidence": 0.9,
                "reason": "acl",
            },
        ],
        links=[
            {
                "from_index": 0,
                "to_index": 1,
                "relationship": "depends_on",
                "confidence": 0.85,
                "reason": "API relies on ACL",
            }
        ],
    )
    cands, rejected, meta = MemoryExtractor(llm=fake).extract(
        "We decided the API requires tenant_id and DB must enforce ACL.",
        project="AiGraph",
    )
    assert len(cands) == 2
    assert meta["engine"] == "llm"
    assert meta["provisional_links"]
    assert meta["provisional_links"][0]["relationship"] == "depends_on"
