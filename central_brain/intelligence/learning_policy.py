"""Phase 6 learning policy — gates when signals may become proposals."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Literal


def _env_bool(name: str, default: bool) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def learning_enabled() -> bool:
    return _env_bool("MEMORY_LEARNING_ENABLED", True)


def learning_min_events() -> int:
    return max(1, _env_int("MEMORY_LEARNING_MIN_EVENTS", 30))


def learning_scope_mode() -> str:
    """project | project_and_global"""
    raw = (os.environ.get("MEMORY_LEARNING_SCOPE") or "project").strip().lower()
    if raw in ("project", "project_and_global"):
        return raw
    return "project"


def learning_max_weight_delta() -> float:
    return max(0.01, min(0.5, _env_float("MEMORY_LEARNING_MAX_WEIGHT_DELTA", 0.15)))


DecisionKind = Literal["ignore", "observe", "propose"]


@dataclass
class PolicyDecision:
    kind: DecisionKind
    reason: str
    evidence_count: int
    min_events: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "reason": self.reason,
            "evidence_count": self.evidence_count,
            "min_events": self.min_events,
        }


def evaluate_evidence(
    evidence_count: int,
    *,
    consistent: bool = True,
    enabled: bool | None = None,
) -> PolicyDecision:
    """
    Ladder:
      1 event → ignore (no policy change)
      < MIN → observe (update aggregates only)
      >= MIN + consistent → propose (pending proposal, never auto-apply)
    """
    if enabled is None:
        enabled = learning_enabled()
    if not enabled:
        return PolicyDecision(
            kind="ignore",
            reason="Learning disabled (MEMORY_LEARNING_ENABLED=false)",
            evidence_count=evidence_count,
            min_events=learning_min_events(),
        )
    min_e = learning_min_events()
    n = max(0, int(evidence_count))
    if n < 1:
        return PolicyDecision(
            kind="ignore",
            reason="No evidence",
            evidence_count=n,
            min_events=min_e,
        )
    if n < min_e:
        return PolicyDecision(
            kind="observe",
            reason=f"Insufficient evidence ({n} < {min_e})",
            evidence_count=n,
            min_events=min_e,
        )
    if not consistent:
        return PolicyDecision(
            kind="observe",
            reason="Evidence present but direction inconsistent",
            evidence_count=n,
            min_events=min_e,
        )
    return PolicyDecision(
        kind="propose",
        reason=f"Sufficient consistent evidence ({n} >= {min_e})",
        evidence_count=n,
        min_events=min_e,
    )


def policy_snapshot() -> dict[str, Any]:
    return {
        "enabled": learning_enabled(),
        "min_events": learning_min_events(),
        "scope": learning_scope_mode(),
        "max_weight_delta": learning_max_weight_delta(),
    }
