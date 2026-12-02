"""Phase 11.0: bot fast search path, embedding cache, model pre-warm."""

from __future__ import annotations

import json

import pytest
from central_brain import rbac
from central_brain.auth import reset_current_user, set_current_user
from central_brain.embeddings.service import EmbeddingService, embed_cache_size
from central_brain.intelligence import fast_path
from central_brain.intelligence.ingest_policy import clear_policy_caches
from central_brain.server import create_app
from central_brain.tools import memory as memory_tools
from central_brain.tools.runtime import configure
from starlette.testclient import TestClient

PROJECT = "FastProj"
OTHER = "FastOther"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("CENTRALBRAIN_RBAC_MODE", "enforce")
    monkeypatch.setenv("MEMORY_PROPOSE_ON_SAVE", "false")
    monkeypatch.setenv("MEMORY_AUTO_ENRICH", "true")
    monkeypatch.setenv("MEMORY_AUTO_REASON_ON_SEARCH", "false")
    monkeypatch.setenv("MEMORY_AI_CONTEXT_COMPRESS", "false")
    monkeypatch.setenv("CENTRALBRAIN_EMBED_PREWARM", "false")
    monkeypatch.delenv("CENTRALBRAIN_BOT_FAST_SEARCH", raising=False)
    clear_policy_caches()
    rbac.reset_denial_cache()
    yield
    clear_policy_caches()
    rbac.reset_denial_cache()


def _call(user, fn, **kwargs):
    ctx = set_current_user(user)
    try:
        return json.loads(fn(**kwargs))
    finally:
        reset_current_user(ctx)


@pytest.fixture()
def seeded(db, admin_token):
    admin = db.get_user_by_token(admin_token)
    db.save(PROJECT, "decision", "Durable fact: the billing service uses Postgres.", user=admin)
    db.save(PROJECT, "architecture", "Billing service talks to the ledger over gRPC.", user=admin)
    db.save(OTHER, "decision", "Secret other-project billing detail lives here.", user=admin)
    bot, btok = db.create_user("p11-fast-bot", role="service", projects=[PROJECT], project_scope="write")
    human, htok = db.create_user("p11-fast-human", role="user", projects=[PROJECT], project_scope="write")
    return {"admin": admin, "bot": bot, "btok": btok, "human": human, "htok": htok}


def _rewrite_spy(monkeypatch):
    calls = {"n": 0}

    def _fake(q, *a, **k):
        calls["n"] += 1
        return {"query": q}

    monkeypatch.setattr("central_brain.intelligence.context_pack.query_rewrite_enabled", lambda: True)
    monkeypatch.setattr("central_brain.intelligence.context_pack.rewrite_query", _fake)
    return calls


def test_use_fast_path_only_for_service_users(seeded, monkeypatch):
    assert fast_path.use_fast_path(seeded["bot"]) is True
    assert fast_path.use_fast_path(seeded["human"]) is False
    assert fast_path.use_fast_path(seeded["admin"]) is False
    assert fast_path.use_fast_path(None) is False
    monkeypatch.setenv("CENTRALBRAIN_BOT_FAST_SEARCH", "off")
    assert fast_path.use_fast_path(seeded["bot"]) is False


def test_bot_memory_search_skips_rewrite_and_evaluations(seeded, monkeypatch):
    calls = _rewrite_spy(monkeypatch)
    out = _call(seeded["bot"], memory_tools.memory_search, query="billing service", project=PROJECT)
    assert out.get("fast_path") is True
    assert "evaluations" not in out
    assert "query_rewrite" not in out
    assert calls["n"] == 0
    assert out["memories"], out
    assert all(m["project"] == PROJECT for m in out["memories"])


def test_human_memory_search_keeps_full_enrichment(seeded, monkeypatch):
    calls = _rewrite_spy(monkeypatch)
    out = _call(seeded["human"], memory_tools.memory_search, query="billing service", project=PROJECT)
    assert "fast_path" not in out
    assert calls["n"] == 1
    assert "evaluations" in out


def test_flag_off_gives_bots_full_enrichment(seeded, monkeypatch):
    monkeypatch.setenv("CENTRALBRAIN_BOT_FAST_SEARCH", "false")
    calls = _rewrite_spy(monkeypatch)
    out = _call(seeded["bot"], memory_tools.memory_search, query="billing service", project=PROJECT)
    assert "fast_path" not in out
    assert calls["n"] == 1
    assert "evaluations" in out


def test_fast_path_same_results_and_no_leak(seeded):
    bot = _call(seeded["bot"], memory_tools.memory_search, query="billing", project=PROJECT)
    human = _call(seeded["human"], memory_tools.memory_search, query="billing", project=PROJECT)
    assert [m["id"] for m in bot["memories"]] == [m["id"] for m in human["memories"]]
    # all-projects search must not leak the project the bot is not a member of
    anywhere = _call(seeded["bot"], memory_tools.memory_search, query="billing detail")
    assert all(m["project"] != OTHER for m in anywhere["memories"])
    assert all(m["project"] != OTHER for m in anywhere.get("low_confidence_hits") or [])
    denied = _call(seeded["bot"], memory_tools.memory_search, query="billing", project=OTHER)
    assert not denied.get("memories")


def test_bot_memory_context_fast(seeded):
    out = _call(seeded["bot"], memory_tools.memory_context, project=PROJECT, focus_query="billing")
    assert out.get("fast_path") is True
    assert "evaluations" not in out
    human = _call(seeded["human"], memory_tools.memory_context, project=PROJECT, focus_query="billing")
    assert "fast_path" not in human and "evaluations" in human


def test_api_search_and_context_fast_for_bot(db, seeded):
    configure(db=db)
    with TestClient(create_app(db=db)) as c:
        hb = {"Authorization": f"Bearer {seeded['btok']}"}
        hh = {"Authorization": f"Bearer {seeded['htok']}"}
        rb = c.get("/api/search", params={"project": PROJECT, "q": "billing"}, headers=hb)
        rh = c.get("/api/search", params={"project": PROJECT, "q": "billing"}, headers=hh)
        assert rb.status_code == 200 and rh.status_code == 200
        assert rb.json().get("fast_path") is True and "evaluations" not in rb.json()
        assert "fast_path" not in rh.json() and "evaluations" in rh.json()
        assert [m["id"] for m in rb.json()["memories"]] == [m["id"] for m in rh.json()["memories"]]
        r = c.get("/api/search", params={"project": OTHER, "q": "billing"}, headers=hb)
        assert r.status_code == 403 or not r.json().get("memories")
        r = c.get("/api/context", params={"project": PROJECT}, headers=hb)
        assert r.status_code == 200 and r.json().get("fast_path") is True
        r = c.get("/api/context", params={"project": OTHER}, headers=hb)
        assert r.status_code == 403 or not r.json().get("memories")


class _CountingProvider:
    def __init__(self, dim: int = 8) -> None:
        self.dim = dim
        self.calls: list[list[str]] = []

    def embed_documents(self, texts):
        self.calls.append(list(texts))
        return [[float(len(t) + i) / 10.0 for i in range(self.dim)] for t in texts]


def test_embedding_cache_hits_and_identical_vectors(monkeypatch):
    monkeypatch.delenv("MEMORY_EMBED_CACHE_SIZE", raising=False)
    p = _CountingProvider()
    svc = EmbeddingService(model_name="m", dimension=8, version="1", provider=p)
    a = svc.embed("hello world")
    b = svc.embed("hello world")
    assert a == b
    assert len(p.calls) == 1
    batch = svc.embed_batch(["hello world", "new text", "new text"])
    assert batch[0] == a and batch[1] == batch[2]
    assert p.calls[-1] == ["new text"]  # only the miss, de-duplicated
    b[0] = 999.0  # callers mutating a result must not poison the cache
    assert svc.embed("hello world") == a
    stats = svc.cache_stats()
    assert stats["size"] == 2 and stats["hits"] >= 3


def test_embedding_cache_bounded_and_disable(monkeypatch):
    monkeypatch.setenv("MEMORY_EMBED_CACHE_SIZE", "2")
    p = _CountingProvider()
    svc = EmbeddingService(model_name="m", dimension=8, version="1", provider=p)
    for t in ("a", "bb", "ccc"):
        svc.embed(t)
    assert svc.cache_stats()["size"] == 2
    svc.embed("a")  # evicted (LRU) -> provider again
    assert len(p.calls) == 4
    monkeypatch.setenv("MEMORY_EMBED_CACHE_SIZE", "0")
    assert embed_cache_size() == 0
    p2 = _CountingProvider()
    svc2 = EmbeddingService(model_name="m", dimension=8, version="1", provider=p2)
    svc2.embed("x")
    svc2.embed("x")
    assert len(p2.calls) == 2
    monkeypatch.setenv("MEMORY_EMBED_CACHE_SIZE", "junk")
    assert embed_cache_size() == 2048


def test_warm_up_fail_open_and_prewarm_flag(monkeypatch):
    p = _CountingProvider()
    svc = EmbeddingService(model_name="m", dimension=8, version="1", provider=p)
    assert svc.warm_up() is True
    assert svc.cache_stats()["size"] == 0

    class _Broken:
        def embed_documents(self, texts):
            raise RuntimeError("model missing")

    assert EmbeddingService(model_name="m", dimension=8, version="1", provider=_Broken()).warm_up() is False

    class _Db:
        embeddings = svc

    monkeypatch.setenv("CENTRALBRAIN_EMBED_PREWARM", "false")
    assert fast_path.start_embedding_prewarm(_Db()) is None
    monkeypatch.setenv("CENTRALBRAIN_EMBED_PREWARM", "true")
    t = fast_path.start_embedding_prewarm(_Db())
    assert t is not None
    t.join(5)
    assert len(p.calls) == 2
