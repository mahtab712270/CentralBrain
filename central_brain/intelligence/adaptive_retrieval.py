"""Phase 6 adaptive retrieval — project-specific ranking weights via approved policies."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from central_brain.db.database import Database
from central_brain.embeddings.service import hybrid_weights
from central_brain.intelligence.learning_policy import learning_max_weight_delta
from central_brain.models import User

WEIGHT_KEYS = ("keyword", "semantic", "importance", "confidence", "recency")


def _normalize_weights(weights: dict[str, float]) -> dict[str, float]:
    out = {k: float(weights.get(k, 0.0)) for k in WEIGHT_KEYS}
    for k in out:
        out[k] = max(0.0, out[k])
    total = sum(out.values())
    if total <= 0:
        return hybrid_weights()
    return {k: v / total for k, v in out.items()}


_POLICY_OVERRIDE: ContextVar[dict[tuple[str, str], dict[str, Any]] | None] = ContextVar(
    "cb_policy_override", default=None)


@contextmanager
def policy_override(project: str, policy_type: str, payload: dict[str, Any]) -> Iterator[None]:
    """Phase 13.5 eval replay: pretend a proposed policy is active for this thread only (never stored)."""
    cur = dict(_POLICY_OVERRIDE.get() or {})
    cur[((project or "").strip(), policy_type)] = dict(payload or {})
    tok = _POLICY_OVERRIDE.set(cur)
    try:
        yield
    finally:
        _POLICY_OVERRIDE.reset(tok)


def _override(project: str, policy_type: str) -> dict[str, Any] | None:
    ov = _POLICY_OVERRIDE.get()
    return None if not ov else ov.get(((project or "").strip(), policy_type))


def resolve_hybrid_weights(
    db: Database | None,
    project: str,
    *,
    user: User | None = None,
) -> dict[str, float]:
    """Active project ranking policy if present; else env hybrid_weights()."""
    baseline = hybrid_weights()
    if db is None or not (project or "").strip():
        return baseline
    payload = _override(project, "ranking_adjustment")
    if payload is None:
        try:
            policy = db.get_active_learning_policy(
                project.strip(), "ranking_adjustment", user=user
            )
        except Exception:
            return baseline
        if policy is None or not policy.active:
            return baseline
        payload = policy.payload or {}
    weights = payload.get("weights") if isinstance(payload.get("weights"), dict) else payload
    if not isinstance(weights, dict):
        return baseline
    merged = dict(baseline)
    for k in WEIGHT_KEYS:
        if k in weights:
            try:
                merged[k] = float(weights[k])
            except (TypeError, ValueError):
                pass
    return _normalize_weights(merged)


def propose_weight_adjustment(
    current: dict[str, float],
    *,
    prefer_semantic: bool | None = None,
    prefer_keyword: bool | None = None,
    delta: float | None = None,
) -> dict[str, float]:
    """Propose a bounded weight shift; never auto-applies."""
    d = delta if delta is not None else learning_max_weight_delta()
    d = abs(float(d))
    proposed = dict(current)
    if prefer_semantic:
        proposed["semantic"] = proposed.get("semantic", 0.4) + d
        proposed["keyword"] = max(0.0, proposed.get("keyword", 0.35) - d * 0.5)
    elif prefer_keyword:
        proposed["keyword"] = proposed.get("keyword", 0.35) + d
        proposed["semantic"] = max(0.0, proposed.get("semantic", 0.4) - d * 0.5)
    return _normalize_weights(proposed)


def clamp_proposed_weights(
    baseline: dict[str, float], proposed: dict[str, float]
) -> dict[str, float]:
    """Ensure each weight stays within ±max_delta of baseline before normalize."""
    max_d = learning_max_weight_delta()
    clamped: dict[str, float] = {}
    for k in WEIGHT_KEYS:
        b = float(baseline.get(k, 0.0))
        p = float(proposed.get(k, b))
        clamped[k] = max(b - max_d, min(b + max_d, p))
    return _normalize_weights(clamped)


def resolve_context_limit(
    db: Database | None,
    project: str,
    *,
    default: int = 10,
    user: User | None = None,
) -> int:
    """Optional approved context_adjustment soft-cap."""
    limit = max(1, min(int(default), 50))
    if db is None or not (project or "").strip():
        return limit
    payload = _override(project, "context_adjustment")
    if payload is None:
        try:
            policy = db.get_active_learning_policy(
                project.strip(), "context_adjustment", user=user
            )
        except Exception:
            return limit
        if policy is None:
            return limit
        payload = policy.payload or {}
    raw = payload.get("limit", payload.get("context_limit"))
    try:
        return max(1, min(int(raw), 50))
    except (TypeError, ValueError):
        return limit


def score_signal_usefulness(events_by_type: dict[str, int]) -> dict[str, Any]:
    """Simple usefulness proxy from event counts."""
    useful = (
        events_by_type.get("feedback_useful", 0)
        + events_by_type.get("memory_confirmed", 0)
        + events_by_type.get("reasoning_success", 0)
    )
    not_useful = (
        events_by_type.get("feedback_not_useful", 0)
        + events_by_type.get("feedback_irrelevant", 0)
        + events_by_type.get("memory_rejected", 0)
        + events_by_type.get("reasoning_failure", 0)
    )
    total = useful + not_useful
    rate = (useful / total) if total else None
    return {
        "useful_count": useful,
        "not_useful_count": not_useful,
        "useful_rate": rate,
        "sample_size": total,
    }
