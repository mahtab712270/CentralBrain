"""Phase 4 LangGraph workflow: conversation → extract → Phase 3 analyze → drafts."""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any, Literal, TypedDict

from central_brain.db.database import Database
from central_brain.intelligence.extractor import MemoryExtractor
from central_brain.intelligence.ingest_policy import (
    check_debounce,
    conversation_monitor_enabled,
    extract_max_candidates,
    extract_min_importance,
    extraction_mode,
    mark_seen,
    policy_snapshot,
    was_seen,
)
from central_brain.intelligence.memory import MemoryIntelligence
from central_brain.models import (
    ForbiddenError,
    MemoryCandidate,
    MemoryDecision,
    User,
    ValidationError,
    contains_secrets,
    source_authority,
    validate_project,
    validate_source,
)

logger = logging.getLogger(__name__)


class MemoryGraphState(TypedDict, total=False):
    request_id: str
    project: str
    user_id: int | None
    session_id: str
    conversation: str
    source: str
    candidates: list[dict[str, Any]]
    filtered_candidates: list[dict[str, Any]]
    related_memories: list[dict[str, Any]]
    decisions: list[dict[str, Any]]
    drafts: list[dict[str, Any]]
    rejected_candidates: list[dict[str, Any]]
    errors: list[str]
    metadata: dict[str, Any]
    monitoring_enabled: bool
    extraction_mode: str
    stop_reason: str
    mode: str  # extract | ingest
    _user: Any  # ephemeral User; not serialized intentionally


def _cand_to_dict(c: MemoryCandidate) -> dict[str, Any]:
    return c.to_dict()


def _dict_to_cand(d: dict[str, Any]) -> MemoryCandidate:
    return MemoryCandidate(
        content=str(d.get("content") or ""),
        project=str(d.get("project") or ""),
        category=str(d.get("category") or "decision"),
        importance=int(d.get("importance") or 3),
        confidence=float(d["confidence"]) if d.get("confidence") is not None else None,
        source=str(d.get("source") or "conversation"),
        reason=str(d.get("reason") or ""),
        existing_memory_id=d.get("existing_memory_id"),
    )


def build_memory_graph(
    *,
    db: Database,
    user: User | None,
    extractor: MemoryExtractor | None = None,
    intel: MemoryIntelligence | None = None,
):
    """Compile LangGraph StateGraph for extract/ingest."""
    from langgraph.graph import END, START, StateGraph

    extractor = extractor or MemoryExtractor()
    intel = intel or MemoryIntelligence(db)

    def validate_request(state: MemoryGraphState) -> MemoryGraphState:
        meta = dict(state.get("metadata") or {})
        meta.setdefault("started_at", time.monotonic())
        meta.update(policy_snapshot())
        errors = list(state.get("errors") or [])
        project = (state.get("project") or "").strip()
        conversation = state.get("conversation") or ""
        try:
            project = validate_project(project)
        except ValidationError as exc:
            errors.append(str(exc))
            return {
                **state,
                "errors": errors,
                "stop_reason": "invalid_request",
                "metadata": meta,
            }
        if not conversation.strip():
            errors.append("conversation is required")
            return {
                **state,
                "errors": errors,
                "stop_reason": "invalid_request",
                "metadata": meta,
            }
        source = state.get("source") or "conversation"
        try:
            source = validate_source(source)
        except ValidationError:
            source = "conversation"
        return {
            **state,
            "project": project,
            "source": source,
            "request_id": state.get("request_id") or str(uuid.uuid4()),
            "session_id": (state.get("session_id") or "").strip(),
            "monitoring_enabled": conversation_monitor_enabled(),
            "extraction_mode": extraction_mode(),
            "candidates": [],
            "filtered_candidates": [],
            "related_memories": [],
            "decisions": [],
            "drafts": [],
            "rejected_candidates": [],
            "errors": errors,
            "metadata": meta,
            "stop_reason": "",
        }

    def check_project_access(state: MemoryGraphState) -> MemoryGraphState:
        if state.get("stop_reason"):
            return state
        errors = list(state.get("errors") or [])
        try:
            if user is not None:
                db.require_project_access(user, state["project"])
        except ForbiddenError as exc:
            errors.append(str(exc))
            return {**state, "errors": errors, "stop_reason": "forbidden"}
        return {
            **state,
            "user_id": user.id if user else None,
        }

    def deduplicate(state: MemoryGraphState) -> MemoryGraphState:
        if state.get("stop_reason"):
            return state
        mode = state.get("mode") or "ingest"
        # Debounce only for full ingest with session_id
        if mode == "ingest":
            ok, reason = check_debounce(state["project"], state.get("session_id") or "")
            if not ok:
                return {
                    **state,
                    "errors": list(state.get("errors") or []) + [reason],
                    "stop_reason": "debounced",
                    "metadata": {
                        **(state.get("metadata") or {}),
                        "debounced": True,
                    },
                }
        return state

    def secret_scan(state: MemoryGraphState) -> MemoryGraphState:
        if state.get("stop_reason"):
            return state
        if contains_secrets(state.get("conversation") or ""):
            return {
                **state,
                "rejected_candidates": [
                    {"reason": "conversation contains secret-like content"}
                ],
                "stop_reason": "secret_blocked",
                "errors": list(state.get("errors") or [])
                + ["secret_scan: blocked"],
            }
        return state

    def extract_candidates(state: MemoryGraphState) -> MemoryGraphState:
        if state.get("stop_reason"):
            return state
        try:
            cands, rejected, extract_meta = extractor.extract(
                state.get("conversation") or "",
                state["project"],
                source=state.get("source") or "conversation",
            )
        except Exception as exc:
            logger.warning("extract failed: %s", type(exc).__name__)
            return {
                **state,
                "errors": list(state.get("errors") or [])
                + [f"extract_failed:{type(exc).__name__}"],
                "stop_reason": "extract_failed",
            }
        # Session-level content dedupe
        kept: list[MemoryCandidate] = []
        rej = list(rejected)
        sid = state.get("session_id") or ""
        for c in cands:
            if was_seen(state["project"], sid, c.content):
                rej.append({"content": c.content[:120], "reason": "session duplicate"})
                continue
            mark_seen(state["project"], sid, c.content)
            kept.append(c)
        meta = dict(state.get("metadata") or {})
        meta["extract"] = extract_meta
        meta["candidates_raw"] = len(cands)
        return {
            **state,
            "candidates": [_cand_to_dict(c) for c in kept],
            "rejected_candidates": rej,
            "metadata": meta,
        }

    def filter_candidates(state: MemoryGraphState) -> MemoryGraphState:
        if state.get("stop_reason"):
            return state
        min_imp = extract_min_importance()
        max_n = extract_max_candidates()
        rejected = list(state.get("rejected_candidates") or [])
        filtered: list[dict[str, Any]] = []
        for d in state.get("candidates") or []:
            imp = int(d.get("importance") or 0)
            if imp < min_imp:
                rejected.append(
                    {
                        "content": str(d.get("content") or "")[:120],
                        "reason": f"importance {imp} < {min_imp}",
                    }
                )
                continue
            if contains_secrets(str(d.get("content") or "")):
                rejected.append(
                    {
                        "content": str(d.get("content") or "")[:120],
                        "reason": "secret in candidate",
                    }
                )
                continue
            filtered.append(d)
        filtered.sort(
            key=lambda x: (
                int(x.get("importance") or 0),
                float(x.get("confidence") or 0),
            ),
            reverse=True,
        )
        if len(filtered) > max_n:
            for dropped in filtered[max_n:]:
                rejected.append(
                    {
                        "content": str(dropped.get("content") or "")[:120],
                        "reason": "over max candidates",
                    }
                )
            filtered = filtered[:max_n]
        meta = dict(state.get("metadata") or {})
        meta["filtered"] = len(filtered)
        meta["rejected"] = len(rejected)
        out: MemoryGraphState = {
            **state,
            "filtered_candidates": filtered,
            "rejected_candidates": rejected,
            "metadata": meta,
        }
        if (state.get("mode") or "ingest") == "extract":
            out["stop_reason"] = "extract_complete"
            meta["duration_ms"] = int(
                (time.monotonic() - float(meta.get("started_at") or time.monotonic()))
                * 1000
            )
            out["metadata"] = meta
        return out

    def retrieve_related_memories(state: MemoryGraphState) -> MemoryGraphState:
        if state.get("stop_reason"):
            return state
        related: list[dict[str, Any]] = []
        for d in state.get("filtered_candidates") or []:
            try:
                hits = db.search(
                    str(d.get("content") or ""),
                    project=state["project"],
                    limit=5,
                    user=user,
                    mode="hybrid",
                )
                related.append(
                    {
                        "candidate": d.get("content"),
                        "related": [
                            {"id": m.id, "content": m.content, "source": m.source}
                            for m in hits
                        ],
                    }
                )
            except Exception:
                continue
        return {**state, "related_memories": related}

    def phase3_analyze(state: MemoryGraphState) -> MemoryGraphState:
        if state.get("stop_reason"):
            return state
        decisions: list[dict[str, Any]] = []
        for d in state.get("filtered_candidates") or []:
            try:
                cand = _dict_to_cand(d)
                decision = intel.analyze(
                    cand,
                    user=user,
                    persist_draft=False,
                )
                payload = decision.to_dict()
                payload["_candidate"] = d
                decisions.append(payload)
            except Exception as exc:
                decisions.append(
                    {
                        "action": "IGNORE",
                        "reason": f"analyze_error:{type(exc).__name__}",
                        "_candidate": d,
                    }
                )
        meta = dict(state.get("metadata") or {})
        meta["analyzed"] = len(decisions)
        return {**state, "decisions": decisions, "metadata": meta}

    def route_and_drafts(state: MemoryGraphState) -> MemoryGraphState:
        """Combine route + authority + create_drafts (+ optional auto_safe)."""
        if state.get("stop_reason"):
            return state
        mode = extraction_mode()
        drafts: list[dict[str, Any]] = []
        ignored = 0
        reviewed = 0
        auto_committed = 0

        if mode == "off":
            meta = dict(state.get("metadata") or {})
            meta["ignored"] = len(state.get("decisions") or [])
            meta["reviewed"] = 0
            meta["drafted"] = 0
            meta["auto_committed"] = 0
            meta["extraction_mode"] = "off"
            meta["duration_ms"] = int(
                (time.monotonic() - float(meta.get("started_at") or time.monotonic()))
                * 1000
            )
            return {
                **state,
                "drafts": [],
                "metadata": meta,
                "stop_reason": "ingest_complete",
                "extraction_mode": "off",
            }

        for dec in state.get("decisions") or []:
            action = str(dec.get("action") or "REVIEW").upper()
            cand_d = dec.get("_candidate") or {}
            if action == "IGNORE":
                ignored += 1
                continue
            # Authority double-check for UPDATE/SUPERSEDE
            if action in ("UPDATE", "SUPERSEDE"):
                eid = dec.get("existing_memory_id")
                if eid:
                    existing = db.get(int(eid))
                    src = str(cand_d.get("source") or state.get("source") or "conversation")
                    if existing is not None and source_authority(src) < source_authority(
                        existing.source
                    ):
                        action = "REVIEW"
                        dec = dict(dec)
                        dec["action"] = "REVIEW"
                        dec["reason"] = (
                            f"{dec.get('reason')}|authority_check: weaker source held"
                        )
            try:
                cand = _dict_to_cand(
                    {
                        **cand_d,
                        "project": state["project"],
                        "source": cand_d.get("source")
                        or state.get("source")
                        or "conversation",
                    }
                )
                decision_obj = MemoryDecision(
                    action=action,
                    confidence=float(dec.get("confidence") or 0.5),
                    reason=str(dec.get("reason") or ""),
                    is_durable=bool(dec.get("is_durable", True)),
                    is_duplicate=bool(dec.get("is_duplicate", False)),
                    is_similar=bool(dec.get("is_similar", False)),
                    is_conflicting=bool(dec.get("is_conflicting", False)),
                    existing_memory_id=dec.get("existing_memory_id"),
                    candidate=cand.to_dict(),
                    related_memories=list(dec.get("related_memories") or []),
                    llm_judged=bool(dec.get("llm_judged", False)),
                    llm_model=dec.get("llm_model"),
                )

                outcome = intel.apply_auto_safe(cand, decision_obj, user)
                if outcome.get("ignored") and outcome.get("action") == "IGNORE":
                    ignored += 1
                    continue
                if outcome.get("auto_committed"):
                    auto_committed += 1
                    drafts.append(
                        {
                            "auto_committed": True,
                            "action": "SAVE",
                            "memory": outcome.get("memory"),
                        }
                    )
                    continue

                draft_payload = outcome.get("draft")
                if draft_payload:
                    drafts.append(draft_payload)
                    if outcome.get("action") == "REVIEW":
                        reviewed += 1
            except Exception as exc:
                logger.warning("draft/commit failed: %s", type(exc).__name__)
                errors = list(state.get("errors") or [])
                errors.append(f"draft_failed:{type(exc).__name__}")
                state = {**state, "errors": errors}

        meta = dict(state.get("metadata") or {})
        meta["ignored"] = ignored
        meta["reviewed"] = reviewed
        meta["drafted"] = len([d for d in drafts if not d.get("auto_committed")])
        meta["auto_committed"] = auto_committed
        meta["duration_ms"] = int(
            (time.monotonic() - float(meta.get("started_at") or time.monotonic())) * 1000
        )
        return {
            **state,
            "drafts": drafts,
            "metadata": meta,
            "stop_reason": "ingest_complete",
            "extraction_mode": mode,
        }

    def after_secret(state: MemoryGraphState) -> Literal["extract_candidates", "__end__"]:
        if state.get("stop_reason") in (
            "secret_blocked",
            "forbidden",
            "invalid_request",
            "debounced",
        ):
            return "__end__"
        return "extract_candidates"

    def after_filter(state: MemoryGraphState) -> Literal["retrieve_related_memories", "__end__"]:
        if state.get("stop_reason") == "extract_complete":
            return "__end__"
        if state.get("stop_reason"):
            return "__end__"
        return "retrieve_related_memories"

    builder = StateGraph(MemoryGraphState)
    builder.add_node("validate_request", validate_request)
    builder.add_node("check_project_access", check_project_access)
    builder.add_node("deduplicate", deduplicate)
    builder.add_node("secret_scan", secret_scan)
    builder.add_node("extract_candidates", extract_candidates)
    builder.add_node("filter_candidates", filter_candidates)
    builder.add_node("retrieve_related_memories", retrieve_related_memories)
    builder.add_node("phase3_analyze", phase3_analyze)
    builder.add_node("route_and_drafts", route_and_drafts)

    builder.add_edge(START, "validate_request")
    builder.add_edge("validate_request", "check_project_access")
    builder.add_edge("check_project_access", "deduplicate")
    builder.add_edge("deduplicate", "secret_scan")
    builder.add_conditional_edges(
        "secret_scan",
        after_secret,
        {"extract_candidates": "extract_candidates", "__end__": END},
    )
    builder.add_edge("extract_candidates", "filter_candidates")
    builder.add_conditional_edges(
        "filter_candidates",
        after_filter,
        {
            "retrieve_related_memories": "retrieve_related_memories",
            "__end__": END,
        },
    )
    builder.add_edge("retrieve_related_memories", "phase3_analyze")
    builder.add_edge("phase3_analyze", "route_and_drafts")
    builder.add_edge("route_and_drafts", END)

    return builder.compile()


def run_extract(
    *,
    db: Database,
    user: User | None,
    project: str,
    conversation: str,
    source: str = "conversation",
    session_id: str = "",
    extractor: MemoryExtractor | None = None,
) -> dict[str, Any]:
    graph = build_memory_graph(db=db, user=user, extractor=extractor)
    final = graph.invoke(
        {
            "project": project,
            "conversation": conversation,
            "source": source,
            "session_id": session_id,
            "mode": "extract",
        }
    )
    return _public_result(final, kind="extract")


def run_ingest(
    *,
    db: Database,
    user: User | None,
    project: str,
    conversation: str,
    source: str = "conversation",
    session_id: str = "",
    extractor: MemoryExtractor | None = None,
    intel: MemoryIntelligence | None = None,
) -> dict[str, Any]:
    graph = build_memory_graph(
        db=db, user=user, extractor=extractor, intel=intel
    )
    final = graph.invoke(
        {
            "project": project,
            "conversation": conversation,
            "source": source,
            "session_id": session_id,
            "mode": "ingest",
        }
    )
    return _public_result(final, kind="ingest")


def _public_result(state: MemoryGraphState, *, kind: str) -> dict[str, Any]:
    meta = dict(state.get("metadata") or {})
    # Strip internal timing / don't leak conversation
    safe_meta = {
        k: v
        for k, v in meta.items()
        if k
        not in (
            "started_at",
        )
    }
    out: dict[str, Any] = {
        "request_id": state.get("request_id"),
        "project": state.get("project"),
        "session_id": state.get("session_id") or "",
        "stop_reason": state.get("stop_reason") or "",
        "errors": list(state.get("errors") or []),
        "rejected_candidates": list(state.get("rejected_candidates") or []),
        "metadata": safe_meta,
        "monitoring_enabled": bool(state.get("monitoring_enabled")),
        "extraction_mode": state.get("extraction_mode") or extraction_mode(),
    }
    if kind == "extract":
        # Prefer filtered list even when empty (do not fall through to unfiltered)
        if "filtered_candidates" in state:
            out["candidates"] = list(state.get("filtered_candidates") or [])
        else:
            out["candidates"] = list(state.get("candidates") or [])
    else:
        out["candidates"] = list(state.get("filtered_candidates") or [])
        out["decisions"] = [
            {k: v for k, v in d.items() if k != "_candidate"}
            for d in (state.get("decisions") or [])
        ]
        out["drafts"] = list(state.get("drafts") or [])
    return out
