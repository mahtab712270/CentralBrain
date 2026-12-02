"""Phase 6 LangGraph learning workflow — aggregate → policy → proposal."""

from __future__ import annotations

from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph

from central_brain.db.database import Database
from central_brain.intelligence.learning_engine import run_aggregation
from central_brain.intelligence.learning_policy import (
    evaluate_evidence,
    learning_enabled,
    policy_snapshot,
)
from central_brain.models import User, validate_project


class LearningGraphState(TypedDict, total=False):
    project: str
    user_id: int | None
    enabled: bool
    status: dict[str, Any]
    aggregation: dict[str, Any]
    policy_decision: dict[str, Any]
    stop_reason: str


def build_learning_graph(
    *,
    db: Database,
    user: User | None,
) -> Any:
    def collect_experience(state: LearningGraphState) -> LearningGraphState:
        project = validate_project(state.get("project") or "")
        if user is not None:
            db.require_project_access(user, project)
        enabled = learning_enabled()
        status = db.learning_status_counts(project, user=user)
        return {
            **state,
            "project": project,
            "enabled": enabled,
            "status": status,
            "stop_reason": "" if enabled else "learning_disabled",
        }

    def aggregate_signals(state: LearningGraphState) -> LearningGraphState:
        if state.get("stop_reason") == "learning_disabled":
            return state
        project = state["project"]
        aggregation = run_aggregation(db, project, user=user)
        return {**state, "aggregation": aggregation}

    def evaluate_learning_candidate(state: LearningGraphState) -> LearningGraphState:
        if state.get("stop_reason") == "learning_disabled":
            return {
                **state,
                "policy_decision": evaluate_evidence(0, enabled=False).to_dict(),
            }
        status = state.get("status") or {}
        n = int(status.get("experience_events") or 0)
        decision = evaluate_evidence(n, consistent=True)
        return {**state, "policy_decision": decision.to_dict()}

    def learning_policy_node(state: LearningGraphState) -> LearningGraphState:
        # Aggregation already created proposals when evidence sufficient;
        # this node records the final decision for callers.
        decision = state.get("policy_decision") or {}
        reason = decision.get("kind") or "observe"
        return {
            **state,
            "stop_reason": state.get("stop_reason") or reason,
        }

    def after_collect(state: LearningGraphState) -> Literal["aggregate_signals", "__end__"]:
        if state.get("stop_reason") == "learning_disabled":
            return "__end__"
        return "aggregate_signals"

    builder = StateGraph(LearningGraphState)
    builder.add_node("collect_experience", collect_experience)
    builder.add_node("aggregate_signals", aggregate_signals)
    builder.add_node("evaluate_learning_candidate", evaluate_learning_candidate)
    builder.add_node("learning_policy", learning_policy_node)

    builder.add_edge(START, "collect_experience")
    builder.add_conditional_edges(
        "collect_experience",
        after_collect,
        {"aggregate_signals": "aggregate_signals", "__end__": END},
    )
    builder.add_edge("aggregate_signals", "evaluate_learning_candidate")
    builder.add_edge("evaluate_learning_candidate", "learning_policy")
    builder.add_edge("learning_policy", END)
    return builder.compile()


def run_learning_evaluate(
    *,
    db: Database,
    user: User | None,
    project: str,
) -> dict[str, Any]:
    """On-demand learning evaluation (no background daemon)."""
    graph = build_learning_graph(db=db, user=user)
    final = graph.invoke(
        {
            "project": project,
            "user_id": user.id if user else None,
        }
    )
    return {
        "project": final.get("project") or project,
        "enabled": final.get("enabled", learning_enabled()),
        "policy": policy_snapshot(),
        "status": final.get("status") or {},
        "aggregation": final.get("aggregation") or {},
        "policy_decision": final.get("policy_decision") or {},
        "stop_reason": final.get("stop_reason") or "",
    }
