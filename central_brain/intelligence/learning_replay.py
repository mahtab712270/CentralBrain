"""Phase 13.5: historical eval replay for learning proposals.

Before a ranking / context / retrieval proposal can be approved, the golden eval set of its space is run twice:
with the current settings and with the proposed policy applied for this thread only (never stored). The result
(current vs proposed metrics, affected questions, expected benefit, regression risk) is attached to the proposal's
``metrics.eval_replay``. Approval refuses a proposal without a fresh replay, or whose replay lowers Recall@5 or MRR
or drops IDK accuracy below 0.9. ``CENTRALBRAIN_LEARNING_REPLAY=off`` removes the requirement (not recommended).
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import TYPE_CHECKING, Any

from central_brain.db.database import utc_now
from central_brain.models import ValidationError

if TYPE_CHECKING:
    from central_brain.db.database import Database
    from central_brain.models import LearningProposal, User

SIMULATED = {"ranking_adjustment", "context_adjustment"}
NEEDS_REPLAY = {"ranking_adjustment", "context_adjustment", "retrieval_policy", "relationship_adjustment",
                "freshness_adjustment"}
IDK_FLOOR = 0.9
MRR_TOLERANCE = 0.0


def required() -> bool:
    return (os.environ.get("CENTRALBRAIN_LEARNING_REPLAY") or "require").strip().lower() not in (
        "0", "off", "false", "no")


def fingerprint(prop: LearningProposal) -> str:
    raw = json.dumps({"t": prop.proposal_type, "v": prop.proposed_value or {}}, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _payload(prop: LearningProposal) -> dict[str, Any]:
    if prop.proposal_type == "ranking_adjustment":
        from central_brain.embeddings.service import hybrid_weights
        from central_brain.intelligence.adaptive_retrieval import clamp_proposed_weights

        w = (prop.proposed_value or {}).get("weights") or prop.proposed_value or {}
        base = hybrid_weights()
        return {"weights": clamp_proposed_weights(base, {**base, **w})}
    return dict(prop.proposed_value or {})


def _summary(m: dict[str, Any]) -> dict[str, Any]:
    return {k: m.get(k) for k in ("questions", "recall@5", "mrr", "idk_accuracy", "citation_coverage")}


def replay(db: Database, proposal_id: int, *, user: User) -> dict[str, Any]:
    from central_brain.intelligence.adaptive_retrieval import policy_override
    from central_brain.intelligence.eval_lab import run_eval
    from central_brain.intelligence.ranking import ranker_name

    prop = db.get_learning_proposal(int(proposal_id), user=user)
    if prop is None:
        raise KeyError(f"Proposal {proposal_id} not found")
    project = prop.project
    db.require_project_access(user, project)
    ranker = ranker_name(None)
    try:
        cur = run_eval(db, project, ranker=ranker, user=user, persist=False, trigger="replay")
    except ValidationError as exc:
        if "No eval questions" not in str(exc):
            raise
        cur = {"metrics": {}, "results": []}
    if not cur["metrics"].get("questions"):
        out = {"ok": False, "reason": "no golden questions in this space: add some before approving",
               "fingerprint": fingerprint(prop), "at": utc_now()}
        db.set_learning_proposal_metrics(prop.id, {**(prop.metrics or {}), "eval_replay": out})
        return out
    simulated = prop.proposal_type in SIMULATED
    if simulated:
        with policy_override(project, prop.proposal_type, _payload(prop)):
            new = run_eval(db, project, ranker=ranker, user=user, persist=False, trigger="replay")
    else:
        new = cur
    c, n = cur["metrics"], new["metrics"]
    cur_by = {r["question_id"]: r for r in cur["results"]}
    affected = []
    for r in new["results"]:
        before = cur_by.get(r["question_id"])
        if before and before["returned_ids"][:5] != r["returned_ids"][:5]:
            affected.append({"question_id": r["question_id"], "question": r["question"][:200],
                             "before_top5": before["returned_ids"][:5], "after_top5": r["returned_ids"][:5],
                             "rr_before": before["metrics"].get("rr"), "rr_after": r["metrics"].get("rr")})
    d_recall = round(float(n.get("recall@5") or 0) - float(c.get("recall@5") or 0), 4)
    d_mrr = round(float(n.get("mrr") or 0) - float(c.get("mrr") or 0), 4)
    idk = n.get("idk_accuracy")
    problems = []
    if d_recall < 0:
        problems.append(f"Recall@5 drops by {-d_recall}")
    if d_mrr < -MRR_TOLERANCE:
        problems.append(f"MRR drops by {-d_mrr}")
    if c.get("unknown_questions") and idk is not None and float(idk) < IDK_FLOOR:
        problems.append(f"IDK accuracy {idk} is below {IDK_FLOOR}")
    worse = sum(1 for a in affected if (a["rr_after"] or 0) < (a["rr_before"] or 0))
    out = {
        "ok": not problems, "problems": problems, "simulated": simulated,
        "note": "" if simulated else "this proposal type cannot be simulated; replay shows the current baseline only",
        "ranker": ranker, "current": _summary(c), "proposed": _summary(n),
        "delta": {"recall@5": d_recall, "mrr": d_mrr},
        "affected_queries": affected[:30], "affected_count": len(affected),
        "expected_benefit": "none" if d_recall <= 0 and d_mrr <= 0 else f"Recall@5 {d_recall:+}, MRR {d_mrr:+}",
        "regression_risk": "high" if problems else ("medium" if worse else "low"),
        "fingerprint": fingerprint(prop), "at": utc_now(),
    }
    db.set_learning_proposal_metrics(prop.id, {**(prop.metrics or {}), "eval_replay": out})
    try:
        db.write_audit(action="learning.replay", user=user, project=project, target_type="learning_proposal",
                       target_id=str(prop.id), detail={"ok": out["ok"], "delta": out["delta"]})
    except Exception:  # noqa: BLE001
        pass
    return out


def check_approvable(prop: LearningProposal) -> None:
    """Raise ValidationError unless the proposal carries a fresh, passing replay (when one is required)."""
    if not required() or prop.proposal_type not in NEEDS_REPLAY:
        return
    rep = (prop.metrics or {}).get("eval_replay")
    if not isinstance(rep, dict):
        raise ValidationError("Run an eval replay first (memory_learning_proposal_replay): approval needs one")
    if rep.get("fingerprint") != fingerprint(prop):
        raise ValidationError("The proposal changed after its eval replay: run the replay again")
    if not rep.get("ok"):
        raise ValidationError("Eval replay shows a regression: " + "; ".join(rep.get("problems") or [rep.get(
            "reason", "not ok")]))
