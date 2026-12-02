"""Phase 13.1: Retrieval 2 ranker (rerank fusion, MMR, graph/code expansion)."""

from __future__ import annotations

import pytest
from central_brain.intelligence import retrieval2
from central_brain.intelligence.ranking import RANKERS


class FakeCE:
    """Scores a doc by how many query words it contains (stands in for the cross-encoder)."""

    def __init__(self):
        self.calls = 0

    def rerank(self, query, docs):
        self.calls += 1
        q = set(query.lower().split())
        return [float(len(q & set(d.lower().split()))) for d in docs]


class BoomCE:
    def rerank(self, query, docs):
        raise RuntimeError("model gone")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("MEMORY_PROPOSE_ON_SAVE", "false")
    monkeypatch.setenv("CENTRALBRAIN_EMBED_PREWARM", "false")
    monkeypatch.setenv("CENTRALBRAIN_CONNECTOR_SCHEDULER", "off")
    retrieval2.set_cross_encoder(FakeCE())
    yield
    retrieval2.set_cross_encoder(None)


def test_r2_registered():
    assert "r2" in RANKERS


def test_fuse_balances_orders():
    rrf = [1, 2, 3, 4]
    ce = {1: 0.1, 2: 0.2, 3: 0.9, 4: 0.0}
    assert retrieval2.fuse(rrf, ce, ce_weight=0.0, k=10) == rrf
    assert retrieval2.fuse(rrf, ce, ce_weight=1.0, k=10)[0] == 3
    mixed = retrieval2.fuse(rrf, ce, ce_weight=0.5, k=10)
    assert set(mixed) == set(rrf) and mixed.index(3) < 2


def test_mmr_pushes_near_duplicate_down():
    vecs = {1: [1.0, 0.0], 2: [1.0, 0.001], 3: [0.0, 1.0], 4: [0.5, 0.5]}
    out = retrieval2.mmr([1, 2, 3, 4], vecs, lam=0.5, dup_sim=0.95)
    assert out[0] == 1 and out.index(2) > out.index(3)
    assert retrieval2.mmr([1, 2, 3, 4], vecs, lam=1.0, dup_sim=0.95) == [1, 2, 3, 4]
    # nothing redundant -> order unchanged
    assert retrieval2.mmr([1, 3], vecs, lam=0.5, dup_sim=0.95) == [1, 3]


class _NonIterableVector:
    """Stands in for pgvector.Vector: has to_list() but no __iter__."""

    def __init__(self, data):
        self._data = [float(x) for x in data]

    def to_list(self):
        return list(self._data)

    def __repr__(self):
        return f"Vector({self._data})"


def test_mmr_accepts_non_iterable_pgvector_vectors():
    """Live 3.9.0 skipped MMR because list(pgvector.Vector) raises TypeError."""
    raw = {
        1: _NonIterableVector([1.0, 0.0]),
        2: _NonIterableVector([1.0, 0.001]),
        3: _NonIterableVector([0.0, 1.0]),
        4: _NonIterableVector([0.5, 0.5]),
    }
    with pytest.raises(TypeError, match="not iterable"):
        list(raw[1])
    assert retrieval2._as_vec(raw[1]) == [1.0, 0.0]
    out = retrieval2.mmr([1, 2, 3, 4], raw, lam=0.5, dup_sim=0.95)
    assert out[0] == 1 and out.index(2) > out.index(3)


def test_mmr_disabled_by_default(monkeypatch):
    monkeypatch.delenv("MEMORY_R2_MMR_LAMBDA", raising=False)
    assert retrieval2.settings()["mmr_lambda"] == 1.0
    monkeypatch.setenv("MEMORY_R2_MMR_LAMBDA", "0.85")
    assert retrieval2.settings()["mmr_lambda"] == 0.85


def test_as_vec_handles_real_pgvector_vector():
    pytest.importorskip("pgvector")
    from pgvector.vector import Vector

    v = Vector([0.25, 0.5, 0.75])
    with pytest.raises(TypeError, match="not iterable"):
        list(v)
    assert retrieval2._as_vec(v) == pytest.approx([0.25, 0.5, 0.75])


@pytest.fixture()
def corpus(db, admin_token):
    admin = db.get_user_by_token(admin_token)
    db.create_project("Acme")
    db.create_project("Studio")
    ids = {}
    ids["orm"] = db.save("Acme", "architecture", "Acme uses Entity Framework 6 for data access in the MVC app.",
                         user=admin).id
    ids["orm2"] = db.save("Acme", "architecture", "Data access layer: Entity Framework 6 database first EDMX model.",
                          user=admin).id
    ids["auth"] = db.save("Acme", "architecture", "Customer login uses ASP.NET Identity cookies.", user=admin).id
    ids["deploy"] = db.save("Acme", "workflow", "Releases are deployed to IIS every Thursday evening.", user=admin).id
    ids["linked"] = db.save("Acme", "convention", "Stored procedures are named usp_<Entity>_<Action>.",
                            user=admin).id
    ids["studio"] = db.save("Studio", "convention", "Studio stores reels in Google Drive.", user=admin).id
    db.create_memory_link(from_memory_id=ids["orm"], to_memory_id=ids["linked"], relationship="related_to",
                          confidence=0.9, source="developer_confirmed", user=admin)
    db.create_memory_link(from_memory_id=ids["orm"], to_memory_id=ids["auth"], relationship="contradicts",
                          confidence=0.9, source="developer_confirmed", user=admin)
    reader, _tok = db.create_user("r2-reader", role="user")
    db.assign_project(reader.id, "Acme", "read")
    return {"admin": admin, "reader": db.get_user_by_id(reader.id), **ids}


def test_r2_search_shape_and_expansion(db, corpus, monkeypatch):
    monkeypatch.setenv("MEMORY_R2_EXPAND_AFTER", "1")
    hits = db.search("Which Entity Framework does Acme use for data access", project="Acme", limit=10,
                     user=corpus["admin"], ranker="r2")
    ids = [int(m.id) for m in hits]
    assert ids and ids[0] in (corpus["orm"], corpus["orm2"])
    assert all((m.why or {}).get("ranker") == "r2" for m in hits)
    assert "rerank" in hits[0].why["stages"]
    assert len(ids) == len(set(ids))
    expanded = [m for m in hits if (m.why or {}).get("expanded_from")]
    for m in expanded:
        assert m.why["relationship"] != "contradicts"
        assert m.why.get("keyword_rank") is None and "semantic_similarity" not in m.why


def test_expansion_never_crosses_acl_or_contradicts(db, corpus):
    m = db.get(corpus["orm"])
    got = retrieval2._expansions(db, [m], {corpus["orm"]}, corpus["reader"], 5)
    rels = {rel for _m, _s, rel in got}
    assert "contradicts" not in rels
    assert all(x.project == "Acme" for x, _s, _r in got)
    assert any(int(x.id) == corpus["linked"] for x, _s, _r in got)


def test_expansion_inserted_after_direct_hits(db, corpus, monkeypatch):
    monkeypatch.setenv("MEMORY_R2_EXPAND_AFTER", "5")
    hits = db.search("Entity Framework", project="Acme", limit=10, user=corpus["admin"], ranker="r2")
    for pos, m in enumerate(hits):
        if (m.why or {}).get("expanded_from"):
            assert pos >= min(5, len([h for h in hits if not (h.why or {}).get("expanded_from")]))


def test_reranker_failure_falls_back_to_rrf(db, corpus):
    retrieval2.set_cross_encoder(BoomCE())
    rrf = db.search("Entity Framework data access", project="Acme", limit=5, user=corpus["admin"], ranker="rrf")
    r2 = db.search("Entity Framework data access", project="Acme", limit=5, user=corpus["admin"], ranker="r2")
    assert r2 and "rerank" not in r2[0].why["stages"]
    direct = [int(m.id) for m in r2 if not m.why.get("expanded_from")]
    assert direct[:2] == [int(m.id) for m in rrf][:2]


def test_reader_never_sees_other_space(db, corpus):
    hits = db.search("reels Google Drive", limit=10, user=corpus["reader"], ranker="r2")
    assert all(m.project == "Acme" for m in hits)


def test_eval_accepts_r2(db, corpus):
    from central_brain.intelligence.eval_lab import run_eval, save_question

    save_question(db, "Acme", "Which ORM handles data access?", expected_memory_ids=[corpus["orm"]],
                  user=corpus["admin"])
    save_question(db, "Acme", "Which Kafka topics does Acme publish?", expect_unknown=True, user=corpus["admin"])
    out = run_eval(db, "Acme", ranker="r2", user=corpus["admin"], persist=False)
    assert out["config"]["ranker"] == "r2" and out["metrics"]["questions"] == 2


def test_default_ranker_is_r2(monkeypatch):
    from central_brain.intelligence.ranking import ranker_name

    monkeypatch.delenv("MEMORY_RANKER", raising=False)
    assert ranker_name() == "r2"
    monkeypatch.setenv("MEMORY_RANKER", "rrf")
    assert ranker_name() == "rrf"
    monkeypatch.setenv("MEMORY_RANKER", "bogus")
    assert ranker_name() == "r2"


def test_warm_up_uses_injected_model():
    assert retrieval2.warm_up() is True
