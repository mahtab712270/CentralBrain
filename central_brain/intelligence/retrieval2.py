"""Retrieval 2 (Phase 13.1): rerank, graph/code expansion and MMR on top of RRF.

Pipeline for ranker ``r2`` (the other stages - ACL, validity window, supersession,
conflict resolution, trust multipliers - already ran in ``db.search``):

1. Candidate pool: the RRF-ordered list (``MEMORY_R2_POOL``, default 30).
2. Local cross-encoder rerank (fastembed ``TextCrossEncoder``, no network after the
   model is cached). The rerank order is fused with the RRF order by weighted
   reciprocal rank (``MEMORY_R2_CE_WEIGHT``), so neither signal alone decides.
3. MMR diversity over memory embeddings (``MEMORY_R2_MMR_LAMBDA``; default 1.0 disables it). When enabled,
   near-duplicates are pushed down instead of filling the top slots.
4. Graph expansion: memories linked to the top hits (``supports``, ``depends_on``,
   ``implements``, ``applies_to``, ``related_to``, ``derived_from``, ``verified_by``;
   never ``contradicts``/``supersedes``) that the caller can read and that are
   currently valid, inserted *after* position ``MEMORY_R2_EXPAND_AFTER``
   so they never displace a direct hit from the top (default 8: on the reference
   golden set an expansion at 6 cost a top-5 hit when a later stage dropped an item). Code refs linked to the top hits
   are attached to ``why.code_refs`` (code expansion).

Expanded memories carry no keyword/semantic signal in ``why``, so abstention
("I don't know") is decided by the direct hits only. Every stage fails open to the
previous order (logged once), so a missing model never breaks search.
"""

from __future__ import annotations

import logging
import math
import os
import threading
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from central_brain.db.database import Database
    from central_brain.models import Memory, User

logger = logging.getLogger(__name__)

RERANK_MODEL_DEFAULT = "Xenova/ms-marco-MiniLM-L-6-v2"
EXPAND_TYPES = ("supports", "depends_on", "implements", "applies_to", "related_to", "derived_from", "verified_by")

_ce_lock = threading.Lock()
_ce_model: Any = None
_ce_failed = False


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        v = float(os.environ.get(name) or default)
    except ValueError:
        v = default
    return max(lo, min(hi, v))


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        v = int(os.environ.get(name) or default)
    except ValueError:
        v = default
    return max(lo, min(hi, v))


def settings() -> dict[str, Any]:
    return {
        "pool": _env_int("MEMORY_R2_POOL", 30, 5, 100),
        "rerank": (os.environ.get("MEMORY_R2_RERANK") or "on").strip().lower() not in ("0", "off", "false", "no"),
        "model": (os.environ.get("MEMORY_R2_RERANK_MODEL") or RERANK_MODEL_DEFAULT).strip(),
        "ce_weight": _env_float("MEMORY_R2_CE_WEIGHT", 0.7, 0.0, 1.0),
        "fuse_k": _env_int("MEMORY_R2_FUSE_K", 10, 1, 100),
        # 1.0 disables MMR. 0.85 is the designed value, but enabling it dropped the
        # golden-set Recall@5 (3.9.1). Stay off until it
        # passes the eval gate. MEMORY_R2_MMR_LAMBDA turns it back on.
        "mmr_lambda": _env_float("MEMORY_R2_MMR_LAMBDA", 1.0, 0.0, 1.0),
        "mmr_dup_sim": _env_float("MEMORY_R2_MMR_DUP_SIM", 0.92, 0.5, 1.0),
        "expand": _env_int("MEMORY_R2_EXPAND", 2, 0, 10),
        "expand_after": _env_int("MEMORY_R2_EXPAND_AFTER", 8, 1, 50),
        "expand_from": _env_int("MEMORY_R2_EXPAND_FROM", 3, 1, 10),
    }


def _cross_encoder(model: str) -> Any:
    global _ce_model, _ce_failed
    if _ce_model is not None or _ce_failed:
        return _ce_model
    with _ce_lock:
        if _ce_model is None and not _ce_failed:
            try:
                from fastembed.rerank.cross_encoder import TextCrossEncoder

                _ce_model = TextCrossEncoder(model_name=model)
            except Exception as exc:  # pragma: no cover - depends on model cache / network
                _ce_failed = True
                logger.warning("retrieval2: reranker unavailable (%s); using RRF order", exc)
    return _ce_model


def warm_up() -> bool:
    """Load the reranker model once (startup pre-warm)."""
    cfg = settings()
    return bool(cfg["rerank"]) and rerank_scores("warm up", ["warm up"], cfg["model"]) is not None


def set_cross_encoder(model: Any) -> None:
    """Tests inject a fake scorer (``rerank(query, docs) -> iterable[float]``)."""
    global _ce_model, _ce_failed
    _ce_model, _ce_failed = model, False


def rerank_scores(query: str, docs: list[str], model: str) -> list[float] | None:
    ce = _cross_encoder(model)
    if ce is None or not docs:
        return None
    try:
        return [float(s) for s in ce.rerank(query, docs)]
    except Exception as exc:
        logger.warning("retrieval2: rerank failed (%s); using RRF order", exc)
        return None


def fuse(rrf_order: list[int], ce_scores: dict[int, float], *, ce_weight: float, k: int) -> list[int]:
    """Weighted reciprocal-rank fusion of the RRF order and the cross-encoder order."""
    ce_order = sorted(ce_scores, key=lambda i: -ce_scores[i])
    ce_pos = {mid: n for n, mid in enumerate(ce_order, start=1)}
    rrf_pos = {mid: n for n, mid in enumerate(rrf_order, start=1)}
    w_ce, w_rrf = ce_weight, 1.0 - ce_weight

    def score(mid: int) -> float:
        s = w_rrf / (k + rrf_pos[mid])
        if mid in ce_pos:
            s += w_ce / (k + ce_pos[mid])
        return s

    return sorted(rrf_order, key=lambda m: (-score(m), rrf_pos[m]))


def _as_vec(value: Any) -> list[float] | None:
    """Coerce a pgvector Vector, ndarray, or sequence into a list of floats.

    pgvector's ``Vector`` has ``to_list()`` / ``to_numpy()`` but is not iterable, so
    ``list(embedding)`` raises ``TypeError: 'Vector' object is not iterable``.
    """
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        to_list = getattr(value, "to_list", None) or getattr(value, "tolist", None)
        if callable(to_list):
            value = to_list()
    return [float(x) for x in value]


def _cos(a: Any, b: Any) -> float:
    a = _as_vec(a)
    b = _as_vec(b)
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def mmr(order: list[int], vecs: dict[int, Any], *, lam: float, dup_sim: float) -> list[int]:
    """Maximal marginal relevance. Relevance = rank position; only clear redundancy moves items."""
    if lam >= 1.0 or len(order) < 3:
        return list(order)
    vecs = {mid: coerced for mid, raw in vecs.items() if (coerced := _as_vec(raw))}
    n = len(order)
    rel = {mid: 1.0 - i / n for i, mid in enumerate(order)}
    remaining = list(order)
    out: list[int] = [remaining.pop(0)]
    while remaining:
        best, best_s = remaining[0], -1e9
        for mid in remaining:
            v = vecs.get(mid)
            red = max((_cos(v, vecs[s]) for s in out if v is not None and s in vecs), default=0.0)
            penalty = red if red >= dup_sim else 0.0
            s = lam * rel[mid] - (1.0 - lam) * penalty
            if s > best_s:
                best, best_s = mid, s
        remaining.remove(best)
        out.append(best)
    return out


def _embeddings(db: Database, ids: list[int]) -> dict[int, Any]:
    if not ids:
        return {}
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id, embedding FROM memories WHERE id = ANY(%s) AND embedding IS NOT NULL", (ids,)
        ).fetchall()
    out: dict[int, list[float]] = {}
    for r in rows:
        vec = _as_vec(r["embedding"])
        if vec:
            out[int(r["id"])] = vec
    return out


def _expansions(db: Database, seeds: list[Memory], exclude: set[int], user: User | None,
                max_n: int) -> list[tuple[Memory, int, str]]:
    if max_n <= 0 or not seeds:
        return []
    seed_ids = [int(m.id) for m in seeds]
    projects = sorted({m.project for m in seeds})
    if user is not None and not user.is_super_admin:
        allowed = set(db.accessible_project_names(user))
        projects = [p for p in projects if p in allowed]
        if not projects:
            return []
    sql = """
        SELECT l.from_memory_id AS seed, l.relationship AS rel, l.confidence AS conf, m.*
        FROM memory_links l JOIN memories m ON m.id = l.to_memory_id
        WHERE l.from_memory_id = ANY(%(seeds)s) AND l.relationship = ANY(%(types)s)
        UNION ALL
        SELECT l.to_memory_id AS seed, l.relationship AS rel, l.confidence AS conf, m.*
        FROM memory_links l JOIN memories m ON m.id = l.from_memory_id
        WHERE l.to_memory_id = ANY(%(seeds)s) AND l.relationship = ANY(%(types)s)
    """
    from central_brain.db.util import utc_now

    now = utc_now()
    with db.connect() as conn:
        rows = conn.execute(sql, {"seeds": seed_ids, "types": list(EXPAND_TYPES)}).fetchall()
    order = {sid: n for n, sid in enumerate(seed_ids)}
    picked: list[tuple[Memory, int, str]] = []
    seen = set(exclude)
    for r in sorted(rows, key=lambda r: (order.get(int(r["seed"]), 99), -float(r["conf"] or 0))):
        mid = int(r["id"])
        if mid in seen or r["project"] not in projects or r["status"] != "active":
            continue
        if (r.get("valid_from") and r["valid_from"] > now) or (r.get("valid_until") and r["valid_until"] <= now):
            continue
        seen.add(mid)
        picked.append((db._row_to_memory(r), int(r["seed"]), str(r["rel"])))
        if len(picked) >= max_n:
            break
    return picked


def _code_refs(db: Database, mems: list[Memory]) -> dict[int, list[str]]:
    ids = [int(m.id) for m in mems]
    if not ids:
        return {}
    try:
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT r.memory_id, e.id FROM memory_code_refs r JOIN code_entities e ON e.id = r.entity_id "
                "WHERE r.memory_id = ANY(%s) AND e.removed_at IS NULL ORDER BY r.memory_id, e.id",
                (ids,),
            ).fetchall()
    except Exception:
        return {}
    out: dict[int, list[str]] = {}
    for r in rows:
        refs = out.setdefault(int(r["memory_id"]), [])
        if len(refs) < 5:
            refs.append(f"C-{int(r['id'])}")
    return out


def apply(db: Database, query: str, ranked: list[Memory], *, limit: int, user: User | None) -> list[Memory]:
    """Return the Retrieval 2 order (at most ``limit`` memories) for an RRF-ordered pool."""
    cfg = settings()
    pool = ranked[: cfg["pool"]]
    if not pool:
        return []
    by_id = {int(m.id): m for m in pool}
    order = [int(m.id) for m in pool]
    stages: list[str] = ["rrf"]

    ce: dict[int, float] = {}
    if cfg["rerank"] and len(order) > 1:
        scores = rerank_scores(query, [by_id[i].content[:2000] for i in order], cfg["model"])
        if scores is not None and len(scores) == len(order):
            ce = dict(zip(order, scores))
            order = fuse(order, ce, ce_weight=cfg["ce_weight"], k=cfg["fuse_k"])
            stages.append("rerank")

    if cfg["mmr_lambda"] < 1.0 and len(order) > 2:
        try:
            vecs = _embeddings(db, order)
            new = mmr(order, vecs, lam=cfg["mmr_lambda"], dup_sim=cfg["mmr_dup_sim"])
            if new != order:
                stages.append("mmr")
            order = new
        except Exception as exc:
            logger.warning("retrieval2: MMR skipped (%s)", exc)

    out = [by_id[i] for i in order[:limit]]
    if cfg["expand"] and len(out) > 0:
        try:
            extra = _expansions(db, out[: cfg["expand_from"]], set(by_id), user, cfg["expand"])
        except Exception as exc:
            logger.warning("retrieval2: graph expansion skipped (%s)", exc)
            extra = []
        if extra:
            stages.append("expand")
            at = min(cfg["expand_after"], len(out))
            for n, (mem, seed, rel) in enumerate(extra):
                mem.why = {"ranker": "r2", "score": 0.0, "keyword_rank": None, "semantic_rank": None,
                           "expanded_from": f"M-{seed}", "relationship": rel,
                           "reasons": [f"linked to M-{seed} ({rel})"]}
                out.insert(at + n, mem)
            out = out[:limit]

    code = _code_refs(db, out[:5])
    for pos, m in enumerate(out, start=1):
        why = dict(m.why or {})
        why["ranker"] = "r2"
        why["r2_position"] = pos
        if int(m.id) in ce:
            why["rerank_score"] = round(ce[int(m.id)], 4)
        if int(m.id) in code:
            why["code_refs"] = code[int(m.id)]
        why["stages"] = stages
        m.why = why
    return out
