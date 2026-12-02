"""Event-driven enrichment for memory_context / memory_search (fail-open)."""

from __future__ import annotations

import logging
from typing import Any

from central_brain.db.database import Database
from central_brain.intelligence.evaluation import MemoryEvaluator
from central_brain.intelligence.ingest_policy import (
    auto_enrich_enabled,
    auto_reason_on_search,
    check_reason_debounce,
)
from central_brain.models import Memory, User

logger = logging.getLogger(__name__)


def attach_evaluations(
    db: Database,
    memories: list[Memory],
    user: User | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """
    Evaluate returned memories (rules only). Fail-open: returns ([], error) on failure.
    """
    if not memories:
        return [], None
    try:
        results = MemoryEvaluator(db).evaluate_many(memories, user=user)
        return [r.to_dict() for r in results], None
    except Exception as exc:
        logger.warning("attach_evaluations failed: %s", type(exc).__name__)
        return [], f"evaluation_failed:{type(exc).__name__}"


def maybe_run_reason(
    db: Database,
    user: User | None,
    project: str,
    question: str,
    *,
    http_client: Any = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """
    Run cognitive reason when project+question set. Debounced per user/project/query.
    Fail-open: (None, error). Debounced: (None, None) with no error (caller may omit cognitive).
    Returns (cognitive_dict, error).
    """
    proj = (project or "").strip()
    q = (question or "").strip()
    if not proj or not q:
        return None, None

    uid = str(user.id) if user is not None else "_"
    allowed, debounce_reason = check_reason_debounce(uid, proj, q)
    if not allowed:
        return None, None  # silently skip duplicate reason within window

    from central_brain.llm.availability import llm_is_available

    if not llm_is_available():
        return None, None

    try:
        from central_brain.intelligence.reasoner import run_reason

        result = run_reason(
            db=db,
            user=user,
            project=proj,
            question=q,
            http_client=http_client,
        )
        cognitive = {
            "answer": result.get("answer") or "",
            "grounded": result.get("grounded"),
            "confidence": result.get("confidence"),
            "supporting": [
                m.get("id") for m in (result.get("supporting_memories") or []) if m.get("id")
            ],
        }
        errors = result.get("errors") or []
        if errors and not cognitive["answer"]:
            return cognitive, f"reason_errors:{','.join(str(e) for e in errors[:3])}"
        return cognitive, None
    except Exception as exc:
        logger.warning("maybe_run_reason failed: %s", type(exc).__name__)
        return None, f"reason_failed:{type(exc).__name__}"


def enrich_context_payload(
    db: Database,
    memories: list[Memory],
    user: User | None = None,
    *,
    base: dict[str, Any] | None = None,
    focus_query: str = "",
    compressor: Any = None,
    fast: bool = False,
) -> dict[str, Any]:
    """Attach evaluations (+ optional AI context compress) when enrich flags are on.

    fast=True (Phase 11.0 bot fast path): skip LLM compression and evaluations.
    """
    out = dict(base or {})
    if fast:
        out["fast_path"] = True
        return out
    project = str(out.get("project") or "")
    if not project and memories:
        project = memories[0].project

    # AI context compression (fail-open) — gated separately from auto_enrich
    try:
        from central_brain.intelligence.context_pack import (
            compress_context,
            context_compress_enabled,
        )

        if context_compress_enabled() and memories and project:
            from central_brain.intelligence.context_pack import approx_tokens

            packed = compress_context(
                project,
                memories,
                focus_query=focus_query,
                compressor=compressor,
            )
            if packed.get("context_text"):
                out["context_text"] = packed["context_text"]
            pack = dict(out.get("context_pack") or {})
            pruned_omitted = list(pack.get("omitted_ids") or [])
            llm_omitted = [
                i for i in (packed.get("omitted_ids") or []) if i not in pruned_omitted
            ]
            pack.update(
                {
                    "llm_compressed": packed.get("llm_compressed"),
                    "cited_ids": packed.get("cited_ids"),
                    "token_budget": packed.get("token_budget"),
                    "llm_model": packed.get("llm_model"),
                    "omitted_ids": pruned_omitted + llm_omitted,
                    "approx_tokens": approx_tokens(str(out.get("context_text") or "")),
                }
            )
            out["context_pack"] = pack
            if packed.get("compress_error"):
                out["context_pack"]["error"] = packed["compress_error"]
    except Exception as exc:
        logger.warning("context compress hook failed: %s", type(exc).__name__)
        out["context_pack_error"] = type(exc).__name__

    if not auto_enrich_enabled():
        return out
    evaluations, err = attach_evaluations(db, memories, user)
    if evaluations:
        out["evaluations"] = evaluations
    if err:
        out["enrichment_error"] = err
    return out


def enrich_search_payload(
    db: Database,
    memories: list[Memory],
    user: User | None = None,
    *,
    project: str = "",
    query: str = "",
    base: dict[str, Any] | None = None,
    http_client: Any = None,
    rewrite_meta: dict[str, Any] | None = None,
    fast: bool = False,
) -> dict[str, Any]:
    """Attach evaluations (+ optional cognitive reason) when enrich flags are on.

    fast=True (Phase 11.0 bot fast path): skip evaluations and the LLM reason step.
    """
    out = dict(base or {})
    if rewrite_meta:
        out["query_rewrite"] = rewrite_meta
    if fast:
        out["fast_path"] = True
        return out

    if not auto_enrich_enabled():
        return out

    errors: list[str] = []
    evaluations, err = attach_evaluations(db, memories, user)
    if evaluations:
        out["evaluations"] = evaluations
    if err:
        errors.append(err)

    if auto_reason_on_search() and (project or "").strip():
        cognitive, rerr = maybe_run_reason(
            db, user, project, query, http_client=http_client
        )
        if cognitive is not None:
            out["cognitive"] = cognitive
        if rerr:
            errors.append(rerr)

    if errors:
        out["enrichment_error"] = "; ".join(errors)
    return out
