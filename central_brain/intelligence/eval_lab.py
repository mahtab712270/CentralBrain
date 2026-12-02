"""Evaluation lab: golden questions per project → retrieval metrics per ranker.

Metrics (answerable questions = those with expected_memory_ids):
- recall@k (k = 1, 3, 5, 10), precision@5, MRR
- citation_coverage: share of answerable questions with ≥1 expected memory in the top 5
  (i.e. a grounded answer could cite a correct source)
- claim_support / unsupported_claim_rate / idk_known_leak: the Known / Evidence / Unknown answer
  (intelligence/grounded.py, 3.6.0) cites an expected memory / has uncited claims / shows Known on an IDK
- idk_accuracy: share of expect_unknown questions where search abstained
  ("no confident match", see intelligence/abstention.py; 2.2.0)
- false_abstain_rate: share of answerable questions where search abstained
  (recall/MRR count an abstention as a miss: the answers list is empty)
- latency p50 / p95 / mean (ms)
Project health (same run): duplicate_rate, contradiction_rate, stale_rate,
auto_save_precision.
"""

from __future__ import annotations

import json
import os
import statistics
import time
from typing import TYPE_CHECKING, Any

from central_brain.db.evals import (
    QUESTION_MAX as QUESTION_MAX,
)
from central_brain.db.evals import (
    TAG_MAX as TAG_MAX,
)
from central_brain.db.evals import (
    _jsonish as _jsonish,
)
from central_brain.db.evals import (
    _row_to_question as _row_to_question,
)
from central_brain.models import (
    User,
    ValidationError,
    normalize_memory_content,
    validate_project,
    validate_search_mode,
)

if TYPE_CHECKING:
    from central_brain.db.database import Database

RECALL_KS = (1, 3, 5, 10)


def _now() -> str:
    from central_brain.db.database import utc_now

    return utc_now()


def unknown_similarity_threshold() -> float:
    try:
        return float(os.environ.get("MEMORY_EVAL_UNKNOWN_SIM") or 0.5)
    except ValueError:
        return 0.5




def save_question(
    db: Database,
    project: str,
    question: str,
    *,
    expected_memory_ids: list[int] | None = None,
    expect_unknown: bool = False,
    tags: list[str] | None = None,
    question_id: int = 0,
    user: User | None = None,
) -> dict[str, Any]:
    return db.save_eval_question(
        project,
        question,
        expected_memory_ids=expected_memory_ids,
        expect_unknown=expect_unknown,
        tags=tags,
        question_id=question_id,
        user=user,
    )



def list_questions(db: Database, project: str, *, user: User | None = None) -> list[dict[str, Any]]:
    return db.list_eval_questions(project, user=user)



def delete_question(db: Database, question_id: int, *, user: User | None = None) -> bool:
    return db.delete_eval_question(question_id, user=user)



def _question_metrics(expected: list[int], returned: list[int]) -> dict[str, float]:
    exp = set(expected)
    out: dict[str, float] = {}
    for k in RECALL_KS:
        out[f"recall@{k}"] = len(exp & set(returned[:k])) / len(exp)
    out["precision@5"] = len(exp & set(returned[:5])) / 5.0
    rr = 0.0
    for i, mid in enumerate(returned, start=1):
        if mid in exp:
            rr = 1.0 / i
            break
    out["rr"] = rr
    out["cited"] = 1.0 if exp & set(returned[:5]) else 0.0
    return out


def _looks_unknown(hits: list[Any]) -> bool:
    if not hits:
        return True
    top = hits[0].why or {}
    if top.get("keyword_rank") is not None:
        return False
    sim = top.get("semantic_similarity")
    return sim is None or float(sim) < unknown_similarity_threshold()


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(pct * (len(ordered) - 1)))))
    return float(ordered[idx])


def project_health(db: Database, project: str) -> dict[str, float]:
    """Store-level quality rates for the project (active, currently valid claims)."""
    from central_brain.intelligence.evaluation import freshness_score

    now = _now()
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM memories
            WHERE project = %s AND status = 'active'
              AND (valid_from IS NULL OR valid_from <= %s)
              AND (valid_until IS NULL OR valid_until > %s)
            """,
            (project, now, now),
        ).fetchall()
        open_conflicts = conn.execute(
            """
            SELECT COUNT(*) AS c FROM memory_links
            WHERE project = %s AND relationship = 'contradicts' AND status = 'active'
            """,
            (project,),
        ).fetchone()["c"]
        auto_rows = conn.execute(
            """
            SELECT d.resulting_memory_id, m.status, m.dismissed_count
            FROM memory_decisions d
            LEFT JOIN memories m ON m.id = d.resulting_memory_id
            WHERE d.project = %s AND d.action = 'SAVE' AND d.resulting_memory_id IS NOT NULL
              AND COALESCE(d.candidate_source, '') <> 'developer_confirmed'
            """,
            (project,),
        ).fetchall()
    mems = [db._row_to_memory(r) for r in rows]
    total = len(mems)
    if total:
        norm = [normalize_memory_content(m.content) for m in mems]
        dupes = total - len(set(norm))
        stale = sum(1 for m in mems if freshness_score(m) < 0.35)
    else:
        dupes = stale = 0
    kept = sum(
        1 for r in auto_rows if r["status"] in ("active", "superseded") and int(r["dismissed_count"] or 0) == 0
    )
    return {
        "active_memories": float(total),
        "duplicate_rate": round(dupes / total, 4) if total else 0.0,
        "contradiction_rate": round(int(open_conflicts) / total, 4) if total else 0.0,
        "stale_rate": round(stale / total, 4) if total else 0.0,
        "auto_save_precision": round(kept / len(auto_rows), 4) if auto_rows else 1.0,
        "auto_saved": float(len(auto_rows)),
    }


def run_eval(
    db: Database,
    project: str,
    *,
    ranker: str = "rrf",
    mode: str = "hybrid",
    k: int = 10,
    user: User | None = None,
    persist: bool = True,
    trigger: str = "manual",
) -> dict[str, Any]:
    """Run every golden question for the project; returns {run_id, config, metrics, results}."""
    from central_brain.intelligence import abstention
    from central_brain.intelligence.ranking import RANKERS

    project = validate_project(project)
    if user is not None:
        db.require_project_access(user, project)
    ranker = (ranker or "rrf").strip().lower()
    if ranker not in RANKERS:
        raise ValidationError(f"ranker must be one of {', '.join(sorted(RANKERS))}")
    mode = validate_search_mode(mode)
    k = max(max(RECALL_KS), min(int(k or 10), 50))
    questions = list_questions(db, project, user=user)
    if not questions:
        raise ValidationError(f"No eval questions for '{project}'. Add some with eval_question_save.")

    results: list[dict[str, Any]] = []
    latencies: list[float] = []
    agg: dict[str, list[float]] = {}
    idk_scores: list[float] = []
    false_abstain: list[float] = []
    unsupported: list[float] = []
    known_leak: list[float] = []
    cfg = abstention.settings()
    for q in questions:
        t0 = time.perf_counter()
        hits = db.search(q["question"], project=project, limit=k, user=user, mode=mode, ranker=ranker)
        conf = abstention.assess(db, q["question"], hits, project=project, user=user, cfg=cfg)
        latency = (time.perf_counter() - t0) * 1000.0
        latencies.append(latency)
        answers, _low = abstention.split_results(hits, conf, cfg)
        abstained = cfg.enabled and not conf.confident
        returned = [int(m.id) for m in answers]
        from central_brain.intelligence import grounded as _g

        gs = _g.build(db, q["question"], answers=answers[:3], leads=_low, confidence=conf,
                      abstained=bool(abstained or not answers))
        if q["expect_unknown"]:
            correct = 1.0 if (abstained or not hits) else 0.0
            idk_scores.append(correct)
            metrics: dict[str, float] = {"idk_correct": correct}
            known_leak.append(1.0 if gs["known"] and correct else 0.0)
        else:
            metrics = _question_metrics(q["expected_memory_ids"], returned)
            st = _g.claim_stats(gs, q["expected_memory_ids"])
            metrics["claim_supported"] = st["claim_supported"]
            unsupported.append(st["unsupported_rate"])
            for key, val in metrics.items():
                agg.setdefault(key, []).append(val)
            false_abstain.append(1.0 if abstained else 0.0)
        metrics["abstained"] = 1.0 if abstained else 0.0
        if conf.top_similarity is not None:
            metrics["top_similarity"] = float(conf.top_similarity)
        metrics["unknown_terms"] = float(len(conf.unknown_terms))
        results.append(
            {
                "question_id": q["id"],
                "question": q["question"],
                "expected_ids": q["expected_memory_ids"],
                "expect_unknown": q["expect_unknown"],
                "returned_ids": returned,
                "metrics": metrics,
                "latency_ms": int(round(latency)),
            }
        )

    def _mean(key: str) -> float:
        vals = agg.get(key) or []
        return round(sum(vals) / len(vals), 4) if vals else 0.0

    summary: dict[str, Any] = {
        "questions": len(questions),
        "answerable": len(questions) - len(idk_scores),
        "unknown_questions": len(idk_scores),
        **{f"recall@{kk}": _mean(f"recall@{kk}") for kk in RECALL_KS},
        "precision@5": _mean("precision@5"),
        "mrr": _mean("rr"),
        "citation_coverage": _mean("cited"),
        # Phase 13.2 grounded answers: share of answerable questions whose Known claims cite an expected memory,
        # share of claims without a resolvable citation, and Known claims shown despite a correct "I don't know".
        "claim_support": _mean("claim_supported"),
        "unsupported_claim_rate": round(sum(unsupported) / len(unsupported), 4) if unsupported else 0.0,
        "idk_known_leak": round(sum(known_leak) / len(known_leak), 4) if known_leak else 0.0,
        "idk_accuracy": round(sum(idk_scores) / len(idk_scores), 4) if idk_scores else None,
        "false_abstain_rate": (
            round(sum(false_abstain) / len(false_abstain), 4) if false_abstain else 0.0
        ),
        "latency_ms_p50": round(_percentile(latencies, 0.5), 2),
        "latency_ms_p95": round(_percentile(latencies, 0.95), 2),
        "latency_ms_mean": round(statistics.fmean(latencies), 2) if latencies else 0.0,
    }
    summary.update(project_health(db, project))
    config: dict[str, Any] = {"ranker": ranker, "mode": mode, "k": k}
    if trigger and trigger != "manual":
        config["trigger"] = trigger
    config["abstain"] = {
        "enabled": cfg.enabled,
        "min_sim": cfg.min_sim,
        "strict_sim": cfg.strict_sim,
        "max_unknown_terms": cfg.max_unknown,
    }

    run_id: int | None = None
    if persist:
        now = _now()
        with db.connect() as conn:
            run_id = db._insert_returning_id(
                conn,
                """
                INSERT INTO eval_runs (project, config, metrics, created_by, created_at)
                VALUES (%s, %s::jsonb, %s::jsonb, %s, %s)
                """,
                (project, json.dumps(config), json.dumps(summary), user.id if user else None, now),
            )
            for r in results:
                conn.execute(
                    """
                    INSERT INTO eval_run_results (
                      run_id, question_id, question, expected_ids, returned_ids, metrics, latency_ms
                    ) VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s)
                    """,
                    (
                        run_id, r["question_id"], r["question"], json.dumps(r["expected_ids"]),
                        json.dumps(r["returned_ids"]), json.dumps(r["metrics"]), r["latency_ms"],
                    ),
                )
            conn.commit()
    return {"run_id": run_id, "project": project, "config": config, "metrics": summary, "results": results}


def list_runs(db: Database, project: str, *, user: User | None = None, limit: int = 20) -> list[dict[str, Any]]:
    return db.list_eval_runs(project, user=user, limit=limit)



def get_run(db: Database, run_id: int, *, user: User | None = None) -> dict[str, Any]:
    return db.get_eval_run(run_id, user=user)



def parse_thresholds(specs: list[str]) -> dict[str, float]:
    """'recall5=0.7' / 'recall@5=0.7' / 'mrr=0.5' → {'recall@5': 0.7, 'mrr': 0.5}."""
    out: dict[str, float] = {}
    for spec in specs or []:
        if "=" not in spec:
            raise ValidationError(f"Bad threshold '{spec}' (use metric=value)")
        key, val = spec.split("=", 1)
        key = key.strip().lower()
        if key.startswith("recall") and "@" not in key:
            key = "recall@" + key[len("recall"):]
        if key.startswith("precision") and "@" not in key:
            key = "precision@" + key[len("precision"):]
        out[key] = float(val)
    return out


def check_thresholds(metrics: dict[str, Any], thresholds: dict[str, float]) -> list[str]:
    """Return human-readable failures (empty = pass)."""
    fails: list[str] = []
    for key, minimum in thresholds.items():
        val = metrics.get(key)
        if val is None:
            fails.append(f"{key}: metric not available")
        elif float(val) < minimum:
            fails.append(f"{key}={float(val):.4f} < {minimum}")
    return fails
