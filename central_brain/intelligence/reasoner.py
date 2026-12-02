"""Phase 5 cognitive reasoning via LangGraph (read-only; never mutates memories)."""

from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any, Literal, TypedDict

import httpx

from central_brain.db.database import Database
from central_brain.intelligence.evaluation import MemoryEvaluator
from central_brain.intelligence.llm_judge import (
    llm_api_key,
    llm_reason_model,
    llm_reason_timeout_sec,
)
from central_brain.intelligence.retrieval import cognitive_retrieve
from central_brain.intelligence.untrusted import (
    UNTRUSTED_NOTICE,
    UNTRUSTED_PROMPT_RULE,
    memory_block,
)
from central_brain.models import User, ValidationError, source_authority, validate_project

logger = logging.getLogger(__name__)

REASON_SYSTEM = """You answer engineering questions using ONLY the provided project memories.
Reply with ONLY JSON (no markdown):
{
  "answer": "concise factual answer",
  "supporting_memory_ids": [ints from the provided list],
  "confidence": 0.0-1.0,
  "grounded": true/false,
  "unsupported_claims": ["..."]
}
If memories are insufficient, set grounded=false and say so clearly in answer.
Never invent project facts not supported by memories.
Respect higher-authority memories over weaker ones when conflicts exist.
A memory with note="Contradicted by #N ..." has lost an open conflict: prefer #N.
""" + UNTRUSTED_PROMPT_RULE


class ReasonGraphState(TypedDict, total=False):
    request_id: str
    project: str
    question: str
    intent: str
    categories: list[str]
    search_query: str
    retrieved: dict[str, Any]
    evaluations: list[dict[str, Any]]
    conflicts: list[dict[str, Any]]
    authority_notes: list[str]
    cognitive_context: str
    answer: str
    supporting_memory_ids: list[int]
    confidence: float
    grounded: bool
    unsupported_claims: list[str]
    errors: list[str]
    metadata: dict[str, Any]
    stop_reason: str


def _classify_intent(question: str) -> tuple[str, list[str]]:
    from central_brain.intelligence.context_pack import keyword_classify_intent

    return keyword_classify_intent(question)


def _call_reason_llm(
    *,
    question: str,
    context: str,
    conflicts: list[dict[str, Any]],
    client: httpx.Client | None = None,
    project: str = "",
) -> dict[str, Any]:
    from central_brain.intelligence.llm_judge import post_chat_completion

    api_key = llm_api_key()
    if not api_key:
        return {
            "answer": (
                "LLM is not configured (MEMORY_LLM_API_KEY). "
                "Based on retrieved memories alone: see supporting_memories; "
                "manual review required for a narrative answer."
            ),
            "supporting_memory_ids": [],
            "confidence": 0.4,
            "grounded": False,
            "unsupported_claims": [],
            "llm": False,
        }
    payload = {
        "question": question,
        "memories_context": context,
        "conflicts": conflicts,
    }
    try:
        result = post_chat_completion(
            messages=[
                {"role": "system", "content": REASON_SYSTEM},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
            ],
            model=llm_reason_model(),
            timeout=llm_reason_timeout_sec(),
            client=client,
            purpose="reason",
            project=project or "",
            user_id=None,
        )
        parsed = result.get("parsed")
        if not isinstance(parsed, dict):
            raise ValidationError("reasoner returned non-object JSON")
        return {
            "answer": str(parsed.get("answer") or "").strip() or "No answer produced.",
            "supporting_memory_ids": [
                int(x)
                for x in (parsed.get("supporting_memory_ids") or [])
                if isinstance(x, int) or (isinstance(x, str) and x.strip().lstrip("-").isdigit())
            ],
            "confidence": float(parsed.get("confidence") if parsed.get("confidence") is not None else 0.5),
            "grounded": bool(parsed.get("grounded", False)),
            "unsupported_claims": list(parsed.get("unsupported_claims") or []),
            "llm": True,
        }
    except Exception as exc:
        logger.warning("reason LLM failed: %s", type(exc).__name__)
        return {
            "answer": (
                "Unable to complete LLM reasoning. Review supporting memories manually. "
                f"({type(exc).__name__})"
            ),
            "supporting_memory_ids": [],
            "confidence": 0.3,
            "grounded": False,
            "unsupported_claims": [],
            "llm": False,
            "error": type(exc).__name__,
        }


def build_reason_graph(*, db: Database, user: User | None, http_client: Any = None):
    from langgraph.graph import END, START, StateGraph

    evaluator = MemoryEvaluator(db)

    def understand_query(state: ReasonGraphState) -> ReasonGraphState:
        meta = {"started_at": time.monotonic()}
        errors: list[str] = []
        try:
            project = validate_project(state.get("project") or "")
        except ValidationError as exc:
            return {
                **state,
                "errors": [str(exc)],
                "stop_reason": "invalid_request",
                "metadata": meta,
            }
        question = (state.get("question") or "").strip()
        if not question:
            return {
                **state,
                "errors": ["question is required"],
                "stop_reason": "invalid_request",
                "metadata": meta,
            }
        if user is not None:
            try:
                db.require_project_access(user, project)
            except Exception as exc:
                return {
                    **state,
                    "errors": [str(exc)],
                    "stop_reason": "forbidden",
                    "metadata": meta,
                }
        intent, cats = _classify_intent(question)
        search_query = question
        rewrite_meta: dict[str, Any] = {}
        try:
            from central_brain.intelligence.context_pack import (
                query_rewrite_enabled,
                rewrite_query,
            )

            if query_rewrite_enabled():
                rewritten = rewrite_query(question)
                rewrite_meta = rewritten
                if rewritten.get("query"):
                    search_query = str(rewritten["query"])
                if rewritten.get("intent"):
                    intent = str(rewritten["intent"])
                if rewritten.get("categories"):
                    cats = list(rewritten["categories"])
        except Exception as exc:
            errors.append(f"rewrite_failed:{type(exc).__name__}")
        meta["query_rewrite"] = rewrite_meta
        return {
            **state,
            "request_id": state.get("request_id") or str(uuid.uuid4()),
            "project": project,
            "question": question,
            "search_query": search_query,
            "intent": intent,
            "categories": cats,
            "errors": errors,
            "metadata": meta,
            "stop_reason": "",
        }

    def retrieve_memories(state: ReasonGraphState) -> ReasonGraphState:
        if state.get("stop_reason"):
            return state
        q = state.get("search_query") or state["question"]
        retrieved = cognitive_retrieve(
            db,
            q,
            project=state["project"],
            user=user,
            limit=10,
            record_usage=True,
        )
        return {**state, "retrieved": retrieved, "conflicts": list(retrieved.get("conflicts") or [])}

    def evaluate_memories(state: ReasonGraphState) -> ReasonGraphState:
        if state.get("stop_reason"):
            return state
        evals: list[dict[str, Any]] = []
        for m in (state.get("retrieved") or {}).get("memories") or []:
            try:
                ev = evaluator.evaluate(int(m["id"]), user=user)
                evals.append(ev.to_dict())
            except Exception:
                continue
        return {**state, "evaluations": evals}

    def resolve_authority(state: ReasonGraphState) -> ReasonGraphState:
        if state.get("stop_reason"):
            return state
        notes: list[str] = []
        mems = (state.get("retrieved") or {}).get("memories") or []
        by_id = {int(m["id"]): m for m in mems}
        for c in state.get("conflicts") or []:
            mid = int(c["memory_id"])
            m = by_id.get(mid)
            if not m:
                continue
            for oid in c.get("conflict_ids") or []:
                other = by_id.get(int(oid)) or (
                    db.get(int(oid)).to_dict() if db.get(int(oid)) else None
                )
                if not other:
                    continue
                a1 = source_authority(str(m.get("source")))
                a2 = source_authority(str(other.get("source")))
                if a1 > a2:
                    notes.append(
                        f"#{mid} ({m.get('source')}) outranks #{oid} ({other.get('source')})"
                    )
                elif a2 > a1:
                    notes.append(
                        f"#{oid} ({other.get('source')}) outranks #{mid} ({m.get('source')})"
                    )
                else:
                    notes.append(f"#{mid} vs #{oid}: equal authority — unresolved")
        return {**state, "authority_notes": notes}

    def build_cognitive_context(state: ReasonGraphState) -> ReasonGraphState:
        if state.get("stop_reason"):
            return state
        lines: list[str] = [
            f"Project: {state['project']}",
            f"Intent: {state.get('intent')}",
            UNTRUSTED_NOTICE,
            "Memories:",
        ]
        used_ids: list[int] = []
        for m in (state.get("retrieved") or {}).get("memories") or []:
            if m.get("status") == "archived":
                continue
            lines.append(
                "- "
                + memory_block(
                    m["id"],
                    m.get("content"),
                    source=m.get("source"),
                    importance=m.get("importance"),
                    status=m.get("status"),
                    verification=m.get("verification_status"),
                    scope=m.get("scope"),
                    note=m.get("conflict_note"),
                )
            )
            used_ids.append(int(m["id"]))
        if state.get("conflicts"):
            lines.append("Conflicts:")
            for c in state["conflicts"]:
                lines.append(f"- {c}")
        if state.get("authority_notes"):
            lines.append("Authority:")
            for n in state["authority_notes"]:
                lines.append(f"- {n}")
        ctx = "\n".join(lines)
        if used_ids:
            db.record_memory_usage(used_ids, event="context", user=user)
        return {**state, "cognitive_context": ctx}

    def reason(state: ReasonGraphState) -> ReasonGraphState:
        if state.get("stop_reason"):
            return state
        mems = (state.get("retrieved") or {}).get("memories") or []
        if not mems:
            return {
                **state,
                "answer": "The project memory does not establish this.",
                "supporting_memory_ids": [],
                "confidence": 0.2,
                "grounded": False,
                "unsupported_claims": [],
                "stop_reason": "no_evidence",
            }
        result = _call_reason_llm(
            question=state["question"],
            context=state.get("cognitive_context") or "",
            conflicts=list(state.get("conflicts") or []),
            client=http_client,
            project=str(state.get("project") or ""),
        )
        # Keep only ids that exist in retrieved set
        allowed = {int(m["id"]) for m in mems}
        support = [i for i in result.get("supporting_memory_ids") or [] if i in allowed]
        if not support and result.get("grounded"):
            # fall back to top active seeds
            support = [
                int(m["id"])
                for m in mems
                if m.get("status") == "active"
            ][:5]
        if support:
            db.record_memory_usage(support, event="reasoning", user=user)
        return {
            **state,
            "answer": result["answer"],
            "supporting_memory_ids": support,
            "confidence": max(0.0, min(1.0, float(result.get("confidence") or 0))),
            "grounded": bool(result.get("grounded")),
            "unsupported_claims": list(result.get("unsupported_claims") or []),
            "metadata": {
                **(state.get("metadata") or {}),
                "llm": result.get("llm"),
            },
        }

    def evaluate_answer(state: ReasonGraphState) -> ReasonGraphState:
        meta = dict(state.get("metadata") or {})
        started = float(meta.get("started_at") or time.monotonic())
        support = list(state.get("supporting_memory_ids") or [])
        conflicts = list(state.get("conflicts") or [])
        grounded = bool(state.get("grounded"))
        if not support:
            grounded = False
        # Authority conflict soft demote
        auth_conflict = any("unresolved" in n for n in (state.get("authority_notes") or []))
        conf = float(state.get("confidence") or 0)
        if auth_conflict:
            conf = min(conf, 0.55)
            grounded = grounded and False if not support else grounded
        if conflicts and not support:
            grounded = False
        meta.update(
            {
                "supporting_memory_count": len(support),
                "conflict_count": len(conflicts),
                "authority_conflict": auth_conflict,
                "grounded": grounded,
                "duration_ms": int((time.monotonic() - started) * 1000),
            }
        )
        # Phase 6: experience signals (no CoT / conversation storage)
        try:
            from central_brain.intelligence.experience import (
                record_experience,
                record_experience_for_memories,
            )

            project = state.get("project") or ""
            if project:
                evt = "reasoning_success" if grounded else "reasoning_failure"
                record_experience(
                    db,
                    project=project,
                    event_type=evt,
                    source="system",
                    confidence=conf,
                    metadata={
                        "grounded": grounded,
                        "supporting_count": len(support),
                        "conflict_count": len(conflicts),
                    },
                    user=user,
                )
                if support:
                    record_experience_for_memories(
                        db,
                        project=project,
                        event_type="memory_supported_answer",
                        memory_ids=support,
                        source="implicit",
                        metadata={"grounded": grounded},
                        user=user,
                    )
                if conflicts:
                    # conflict strings may include ids — only mark when we have support set
                    pass
        except Exception:
            pass
        return {
            **state,
            "grounded": grounded,
            "confidence": conf,
            "metadata": meta,
            "stop_reason": state.get("stop_reason") or "complete",
        }

    def after_understand(state: ReasonGraphState) -> Literal["retrieve_memories", "__end__"]:
        if state.get("stop_reason") in ("invalid_request", "forbidden"):
            return "__end__"
        return "retrieve_memories"

    builder = StateGraph(ReasonGraphState)
    builder.add_node("understand_query", understand_query)
    builder.add_node("retrieve_memories", retrieve_memories)
    builder.add_node("evaluate_memories", evaluate_memories)
    builder.add_node("resolve_authority", resolve_authority)
    builder.add_node("build_cognitive_context", build_cognitive_context)
    builder.add_node("reason", reason)
    builder.add_node("evaluate_answer", evaluate_answer)

    builder.add_edge(START, "understand_query")
    builder.add_conditional_edges(
        "understand_query",
        after_understand,
        {"retrieve_memories": "retrieve_memories", "__end__": END},
    )
    builder.add_edge("retrieve_memories", "evaluate_memories")
    builder.add_edge("evaluate_memories", "resolve_authority")
    builder.add_edge("resolve_authority", "build_cognitive_context")
    builder.add_edge("build_cognitive_context", "reason")
    builder.add_edge("reason", "evaluate_answer")
    builder.add_edge("evaluate_answer", END)
    return builder.compile()


def run_reason(
    *,
    db: Database,
    user: User | None,
    project: str,
    question: str,
    http_client: Any = None,
) -> dict[str, Any]:
    graph = build_reason_graph(db=db, user=user, http_client=http_client)
    final = graph.invoke({"project": project, "question": question})
    mems = (final.get("retrieved") or {}).get("memories") or []
    by_id = {int(m["id"]): m for m in mems}
    support = [
        by_id[i] for i in (final.get("supporting_memory_ids") or []) if i in by_id
    ]
    return {
        "request_id": final.get("request_id"),
        "project": final.get("project"),
        "question": final.get("question"),
        "intent": final.get("intent"),
        "answer": final.get("answer") or "",
        "supporting_memories": support,
        "related_memories": mems,
        "conflicts": final.get("conflicts") or [],
        "authority_notes": final.get("authority_notes") or [],
        "confidence": final.get("confidence"),
        "grounded": final.get("grounded"),
        "unsupported_claims": final.get("unsupported_claims") or [],
        "evaluations": final.get("evaluations") or [],
        "errors": final.get("errors") or [],
        "metadata": {
            k: v
            for k, v in (final.get("metadata") or {}).items()
            if k != "started_at"
        },
        "stop_reason": final.get("stop_reason"),
        "answer_structure": _answer_structure(db, question, final, support, mems),
    }


def _answer_structure(db: Database, question: str, final: dict[str, Any], support: list[dict[str, Any]],
                      mems: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Phase 13.2: Known / Evidence / Unknown for the reasoner (deterministic, cited)."""
    from central_brain.intelligence import grounded

    if not grounded.enabled():
        return None
    try:
        claims = [(grounded.lead(str(m.get("content") or "")), [f"M-{int(m['id'])}"]) for m in support[:5]]
        return grounded.build(db, question, answers=support, leads=mems, claims=claims,
                              unsupported=[str(c) for c in (final.get("unsupported_claims") or []) if c],
                              abstained=not (final.get("grounded") and support))
    except Exception:  # noqa: BLE001
        return None
