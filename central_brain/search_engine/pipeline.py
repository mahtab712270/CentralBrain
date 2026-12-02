"""Search Engine RAG pipeline: dual-LLM analysis + optional SSE streaming."""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable

from central_brain.db.database import Database
from central_brain.intelligence.llm_judge import (
    llm_api_key,
    llm_reason_timeout_sec,
    llm_search_engine_memory_model,
    llm_search_engine_model,
    llm_search_engine_module_model,
)
from central_brain.intelligence.retrieval import cognitive_retrieve
from central_brain.models import User, ValidationError, sanitize_fts_query, validate_project
from central_brain.search_engine.context import (
    FILE_PREVIEW_CHARS,
    MAX_FILES_PER_MODULE,
    MAX_MODULES,
    build_memories_only_context,
    build_modules_only_context,
    module_detail_dict,
    module_summary_dict,
    module_to_context_dict,
    rank_module_files,
)
from central_brain.search_engine.prompts import (
    SEARCH_ENGINE_MEMORY_ANALYST_SYSTEM,
    SEARCH_ENGINE_MODULE_ANALYST_SYSTEM,
    SEARCH_ENGINE_SYNTH_STREAM_SYSTEM,
    SEARCH_ENGINE_SYNTH_SYSTEM,
)
from central_brain.search_engine.schema import ensure_schema
from central_brain.search_engine.store import record_log

logger = logging.getLogger(__name__)

ANALYST_MAX_TOKENS = 1024
SYNTH_MAX_TOKENS = 2048

_JSON_TRAILER_RE = re.compile(
    r"\n---JSON---\s*\n?",
    re.IGNORECASE,
)


def _parse_id_list(raw: Any) -> list[int]:
    out: list[int] = []
    for x in raw or []:
        if isinstance(x, int):
            out.append(x)
        elif isinstance(x, str) and x.strip().lstrip("-").isdigit():
            out.append(int(x.strip()))
    return out


def _split_stream_answer(raw: str) -> tuple[str, dict[str, Any]]:
    """Split synthesizer stream text into prose answer + trailing JSON object."""
    text = (raw or "").strip()
    m = _JSON_TRAILER_RE.search(text)
    if not m:
        return text, {}
    answer = text[: m.start()].strip()
    trailer = text[m.end() :].strip()
    if not trailer:
        return answer, {}
    try:
        from central_brain.intelligence.llm_judge import _extract_json_value

        parsed = _extract_json_value(trailer)
        if isinstance(parsed, dict):
            return answer, parsed
    except Exception:
        pass
    try:
        parsed = json.loads(trailer)
        if isinstance(parsed, dict):
            return answer, parsed
    except Exception:
        pass
    return answer, {}


def _empty_analyst(*, kind: str) -> dict[str, Any]:
    if kind == "memories":
        return {
            "notes": "",
            "supporting_memory_ids": [],
            "confidence": 0.0,
            "llm": False,
        }
    return {
        "notes": "",
        "supporting_module_ids": [],
        "key_paths": [],
        "confidence": 0.0,
        "llm": False,
    }


def _call_memory_analyst(
    *,
    question: str,
    context: str,
    project: str = "",
    client: Any = None,
) -> dict[str, Any]:
    from central_brain.intelligence.llm_judge import post_chat_completion

    if not llm_api_key():
        return _empty_analyst(kind="memories")
    if "(none)" in context and "Memories:\n(none)" in context.replace("\r", ""):
        return {
            "notes": "No memories retrieved.",
            "supporting_memory_ids": [],
            "confidence": 0.1,
            "llm": False,
        }
    try:
        result = post_chat_completion(
            messages=[
                {"role": "system", "content": SEARCH_ENGINE_MEMORY_ANALYST_SYSTEM},
                {
                    "role": "user",
                    "content": json.dumps(
                        {"question": question, "context": context},
                        ensure_ascii=False,
                    ),
                },
            ],
            model=llm_search_engine_memory_model(),
            timeout=llm_reason_timeout_sec(),
            max_tokens=ANALYST_MAX_TOKENS,
            client=client,
            purpose="search_engine_memories",
            project=project or "",
            user_id=None,
        )
        parsed = result.get("parsed")
        if not isinstance(parsed, dict):
            raise ValidationError("memory analyst returned non-object JSON")
        return {
            "notes": str(parsed.get("notes") or "").strip(),
            "supporting_memory_ids": _parse_id_list(parsed.get("supporting_memory_ids")),
            "confidence": float(
                parsed.get("confidence") if parsed.get("confidence") is not None else 0.5
            ),
            "llm": True,
        }
    except Exception as exc:
        logger.warning("search_engine memory analyst failed: %s", type(exc).__name__)
        out = _empty_analyst(kind="memories")
        out["error"] = type(exc).__name__
        out["notes"] = f"Memory analysis unavailable ({type(exc).__name__})."
        return out


def _call_module_analyst(
    *,
    question: str,
    context: str,
    project: str = "",
    client: Any = None,
) -> dict[str, Any]:
    from central_brain.intelligence.llm_judge import post_chat_completion

    if not llm_api_key():
        return _empty_analyst(kind="modules")
    if "Modules:\n(none)" in context.replace("\r", ""):
        return {
            "notes": "No modules retrieved.",
            "supporting_module_ids": [],
            "key_paths": [],
            "confidence": 0.1,
            "llm": False,
        }
    try:
        result = post_chat_completion(
            messages=[
                {"role": "system", "content": SEARCH_ENGINE_MODULE_ANALYST_SYSTEM},
                {
                    "role": "user",
                    "content": json.dumps(
                        {"question": question, "context": context},
                        ensure_ascii=False,
                    ),
                },
            ],
            model=llm_search_engine_module_model(),
            timeout=llm_reason_timeout_sec(),
            max_tokens=ANALYST_MAX_TOKENS,
            client=client,
            purpose="search_engine_modules",
            project=project or "",
            user_id=None,
        )
        parsed = result.get("parsed")
        if not isinstance(parsed, dict):
            raise ValidationError("module analyst returned non-object JSON")
        key_paths = parsed.get("key_paths") or []
        if not isinstance(key_paths, list):
            key_paths = []
        return {
            "notes": str(parsed.get("notes") or "").strip(),
            "supporting_module_ids": _parse_id_list(parsed.get("supporting_module_ids")),
            "key_paths": [str(p) for p in key_paths if p],
            "confidence": float(
                parsed.get("confidence") if parsed.get("confidence") is not None else 0.5
            ),
            "llm": True,
        }
    except Exception as exc:
        logger.warning("search_engine module analyst failed: %s", type(exc).__name__)
        out = _empty_analyst(kind="modules")
        out["error"] = type(exc).__name__
        out["notes"] = f"Module analysis unavailable ({type(exc).__name__})."
        return out


def _synth_user_payload(
    *,
    question: str,
    memory_analyst: dict[str, Any],
    module_analyst: dict[str, Any],
) -> str:
    return json.dumps(
        {
            "question": question,
            "memory_analyst": {
                "notes": memory_analyst.get("notes") or "",
                "supporting_memory_ids": memory_analyst.get("supporting_memory_ids") or [],
                "confidence": memory_analyst.get("confidence"),
            },
            "module_analyst": {
                "notes": module_analyst.get("notes") or "",
                "supporting_module_ids": module_analyst.get("supporting_module_ids") or [],
                "key_paths": module_analyst.get("key_paths") or [],
                "confidence": module_analyst.get("confidence"),
            },
        },
        ensure_ascii=False,
    )


def _call_search_engine_llm(
    *,
    question: str,
    context: str = "",
    project: str = "",
    client: Any = None,
    memory_analyst: dict[str, Any] | None = None,
    module_analyst: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Non-stream synthesizer (JSON). Supports legacy context-only callers."""
    from central_brain.intelligence.llm_judge import post_chat_completion

    api_key = llm_api_key()
    if not api_key:
        return {
            "answer": (
                "LLM is not configured (MEMORY_LLM_API_KEY). "
                "See supporting_memories and supporting_modules for retrieved sources; "
                "manual review required for a narrative answer."
            ),
            "supporting_memory_ids": list(
                (memory_analyst or {}).get("supporting_memory_ids") or []
            ),
            "supporting_module_ids": list(
                (module_analyst or {}).get("supporting_module_ids") or []
            ),
            "confidence": 0.4,
            "grounded": False,
            "unsupported_claims": [],
            "llm": False,
        }

    if memory_analyst is not None or module_analyst is not None:
        user_content = _synth_user_payload(
            question=question,
            memory_analyst=memory_analyst or _empty_analyst(kind="memories"),
            module_analyst=module_analyst or _empty_analyst(kind="modules"),
        )
        system = SEARCH_ENGINE_SYNTH_SYSTEM
    else:
        user_content = json.dumps(
            {"question": question, "context": context},
            ensure_ascii=False,
        )
        system = SEARCH_ENGINE_SYNTH_SYSTEM

    try:
        result = post_chat_completion(
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user_content},
            ],
            model=llm_search_engine_model(),
            timeout=llm_reason_timeout_sec(),
            max_tokens=SYNTH_MAX_TOKENS,
            client=client,
            purpose="search_engine",
            project=project or "",
            user_id=None,
        )
        parsed = result.get("parsed")
        if not isinstance(parsed, dict):
            raise ValidationError("search_engine returned non-object JSON")
        return {
            "answer": str(parsed.get("answer") or "").strip() or "No answer produced.",
            "supporting_memory_ids": _parse_id_list(parsed.get("supporting_memory_ids")),
            "supporting_module_ids": _parse_id_list(parsed.get("supporting_module_ids")),
            "confidence": float(
                parsed.get("confidence") if parsed.get("confidence") is not None else 0.5
            ),
            "grounded": bool(parsed.get("grounded", False)),
            "unsupported_claims": list(parsed.get("unsupported_claims") or []),
            "llm": True,
        }
    except Exception as exc:
        logger.warning("search_engine LLM failed: %s", type(exc).__name__)
        return {
            "answer": (
                "Unable to complete Search Engine reasoning. "
                "Review supporting memories and modules manually. "
                f"({type(exc).__name__})"
            ),
            "supporting_memory_ids": list(
                (memory_analyst or {}).get("supporting_memory_ids") or []
            ),
            "supporting_module_ids": list(
                (module_analyst or {}).get("supporting_module_ids") or []
            ),
            "confidence": 0.3,
            "grounded": False,
            "unsupported_claims": [],
            "llm": False,
            "error": type(exc).__name__,
        }


def _stream_synthesize(
    *,
    question: str,
    memory_analyst: dict[str, Any],
    module_analyst: dict[str, Any],
    project: str = "",
    client: Any = None,
    on_delta: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Stream synthesizer; optionally emit answer deltas (JSON trailer withheld)."""
    from central_brain.intelligence.llm_judge import stream_chat_completion

    if not llm_api_key():
        return _call_search_engine_llm(
            question=question,
            project=project,
            client=client,
            memory_analyst=memory_analyst,
            module_analyst=module_analyst,
        )

    user_content = _synth_user_payload(
        question=question,
        memory_analyst=memory_analyst,
        module_analyst=module_analyst,
    )
    buffer = ""
    visible = ""
    trailer_started = False
    try:
        for ev in stream_chat_completion(
            messages=[
                {"role": "system", "content": SEARCH_ENGINE_SYNTH_STREAM_SYSTEM},
                {"role": "user", "content": user_content},
            ],
            model=llm_search_engine_model(),
            timeout=llm_reason_timeout_sec(),
            max_tokens=SYNTH_MAX_TOKENS,
            client=client,
            purpose="search_engine",
            project=project or "",
            user_id=None,
        ):
            if ev.get("type") != "delta":
                continue
            piece = str(ev.get("text") or "")
            if not piece:
                continue
            buffer += piece
            if trailer_started:
                continue
            m = _JSON_TRAILER_RE.search(buffer)
            if m:
                trailer_started = True
                new_visible = buffer[: m.start()]
                chunk = new_visible[len(visible) :]
                visible = new_visible
                if chunk and on_delta:
                    on_delta(chunk)
                continue
            # Hold back a short suffix so ---JSON--- can still match across chunks
            hold = 12
            safe = buffer[:-hold] if len(buffer) > hold else ""
            if len(safe) > len(visible):
                chunk = safe[len(visible) :]
                visible = safe
                if chunk and on_delta:
                    on_delta(chunk)

        answer, meta = _split_stream_answer(buffer)
        if not trailer_started and on_delta and len(answer) > len(visible):
            on_delta(answer[len(visible) :])
        if not answer:
            answer = "No answer produced."
        return {
            "answer": answer,
            "supporting_memory_ids": _parse_id_list(meta.get("supporting_memory_ids")),
            "supporting_module_ids": _parse_id_list(meta.get("supporting_module_ids")),
            "confidence": float(
                meta.get("confidence") if meta.get("confidence") is not None else 0.5
            ),
            "grounded": bool(meta.get("grounded", False)),
            "unsupported_claims": list(meta.get("unsupported_claims") or []),
            "llm": True,
        }
    except Exception as exc:
        logger.warning("search_engine stream synth failed: %s", type(exc).__name__)
        return _call_search_engine_llm(
            question=question,
            project=project,
            client=client,
            memory_analyst=memory_analyst,
            module_analyst=module_analyst,
        )


def _load_module_files_ranked(
    db: Database,
    module_id: int,
    query: str,
) -> list[Any]:
    """Two-phase load: meta → rank → fetch content for winners only."""
    meta = db.list_module_file_meta(module_id)
    if not meta:
        return []
    ranked_meta = rank_module_files(query, meta)
    # Fetch a slightly larger candidate set then re-rank with content.
    candidate_ids = [
        int(f["id"]) for f in ranked_meta[: max(MAX_FILES_PER_MODULE * 2, 12)] if f.get("id")
    ]
    files = db.get_module_files_by_ids(candidate_ids)
    file_dicts = [
        {
            "id": f.id,
            "path": f.path,
            "kind": f.kind,
            "content": (f.content or "")[:FILE_PREVIEW_CHARS],
            "_obj": f,
        }
        for f in files
    ]
    ranked = rank_module_files(query, file_dicts)[:MAX_FILES_PER_MODULE]
    return [fd["_obj"] for fd in ranked]


def _retrieve_modules(
    db: Database,
    query: str,
    *,
    project: str,
    user: User | None,
    limit: int = MAX_MODULES,
) -> list[dict[str, Any]]:
    modules = db.search_modules(
        query,
        project=project,
        user=user,
        mode="hybrid",
        limit=limit,
    )
    if not modules:
        fts_ok = bool(sanitize_fts_query(query))
        if fts_ok:
            try:
                modules = db.search_modules(
                    query,
                    project=project,
                    user=user,
                    mode="semantic",
                    limit=limit,
                )
            except Exception as exc:
                logger.debug(
                    "search_engine semantic module fallback failed: %s",
                    type(exc).__name__,
                )
                modules = []

    out: list[dict[str, Any]] = []
    for m in modules:
        files = _load_module_files_ranked(db, m.id, query)
        out.append(module_to_context_dict(m, files, query=query))
    return out


def _error_result(
    *,
    db: Database,
    request_id: str,
    project: str,
    question: str,
    user: User | None,
    source: str,
    started: float,
    stop_reason: str,
    errors: list[str],
    timing: dict[str, int],
) -> dict[str, Any]:
    latency_ms = int((time.monotonic() - started) * 1000)
    timing["total_ms"] = latency_ms
    result = {
        "request_id": request_id,
        "project": project or "",
        "question": question or "",
        "answer": "",
        "grounded": False,
        "confidence": 0.0,
        "supporting_memories": [],
        "related_memories": [],
        "supporting_modules": [],
        "related_modules": [],
        "unsupported_claims": [],
        "metadata": {"timing": timing},
        "stop_reason": stop_reason,
        "errors": errors,
        "log_id": None,
    }
    result["log_id"] = record_log(
        db,
        request_id=request_id,
        project=str(project or ""),
        question=question or "(empty)",
        answer="",
        grounded=False,
        confidence=0.0,
        stop_reason=stop_reason,
        user_id=user.id if user else None,
        source=source,
        latency_ms=latency_ms,
        error="; ".join(errors)[:500] if errors else None,
    )
    return result


def _answer_structure(db: Database, question: str, answer: str, grounded_ok: bool,
                      supporting_memories: list[dict[str, Any]], supporting_modules: list[dict[str, Any]],
                      memories: list[dict[str, Any]], llm_result: dict[str, Any]) -> dict[str, Any] | None:
    """Phase 13.2: Known / Evidence / Unknown for the Search Engine answer (deterministic, cited)."""
    from central_brain.intelligence import grounded

    if not grounded.enabled():
        return None
    try:
        claims = [(grounded.lead(str(m.get("content") or "")), [f"M-{int(m['id'])}"]) for m in supporting_memories[:5]]
        claims += [(f"Module {m.get('name') or m.get('id')}: {grounded.lead(str(m.get('description') or ''))}",
                    [f"MOD-{int(m['id'])}"]) for m in supporting_modules[:3] if m.get("id") is not None]
        unsupported = [str(c) for c in (llm_result.get("unsupported_claims") or []) if c]
        unsupported += grounded.uncited_sentences(answer, section="Known")
        return grounded.build(db, question, answers=supporting_memories, leads=memories, claims=claims,
                              modules=supporting_modules, unsupported=unsupported, abstained=not grounded_ok)
    except Exception:  # noqa: BLE001 - the structure is additive and must never break an answer
        return None


def _finalize_result(
    *,
    db: Database,
    user: User | None,
    request_id: str,
    project: str,
    question: str,
    intent: str,
    source: str,
    started: float,
    timing: dict[str, int],
    rewrite_meta: dict[str, Any],
    memories: list[dict[str, Any]],
    modules: list[dict[str, Any]],
    llm_result: dict[str, Any],
    memory_analyst: dict[str, Any] | None = None,
    module_analyst: dict[str, Any] | None = None,
) -> dict[str, Any]:
    allowed_mem = {int(m["id"]) for m in memories if m.get("id") is not None}
    allowed_mod = {int(m["id"]) for m in modules if m.get("id") is not None}
    support_mem_ids = [
        i for i in llm_result.get("supporting_memory_ids") or [] if i in allowed_mem
    ]
    support_mod_ids = [
        i for i in llm_result.get("supporting_module_ids") or [] if i in allowed_mod
    ]

    # Fall back to analyst citations when synth omitted ids
    if not support_mem_ids and memory_analyst:
        support_mem_ids = [
            i
            for i in memory_analyst.get("supporting_memory_ids") or []
            if i in allowed_mem
        ]
    if not support_mod_ids and module_analyst:
        support_mod_ids = [
            i
            for i in module_analyst.get("supporting_module_ids") or []
            if i in allowed_mod
        ]

    if (
        not support_mem_ids
        and not support_mod_ids
        and llm_result.get("grounded")
    ):
        support_mem_ids = [
            int(m["id"]) for m in memories if m.get("status") == "active" and m.get("id")
        ][:5]
        if not support_mem_ids:
            support_mod_ids = [int(m["id"]) for m in modules if m.get("id")][:3]

    grounded = bool(llm_result.get("grounded")) and bool(support_mem_ids or support_mod_ids)
    confidence = max(0.0, min(1.0, float(llm_result.get("confidence") or 0)))
    if not support_mem_ids and not support_mod_ids:
        grounded = False

    if support_mem_ids:
        try:
            db.record_memory_usage(support_mem_ids, event="reasoning", user=user)
        except Exception:
            pass

    mem_by_id = {int(m["id"]): m for m in memories if m.get("id") is not None}
    mod_by_id = {int(m["id"]): m for m in modules if m.get("id") is not None}
    supporting_memories = [mem_by_id[i] for i in support_mem_ids if i in mem_by_id]
    supporting_modules = [
        module_detail_dict(mod_by_id[i]) for i in support_mod_ids if i in mod_by_id
    ]
    related_modules = [module_summary_dict(m) for m in modules]

    latency_ms = int((time.monotonic() - started) * 1000)
    timing["total_ms"] = latency_ms
    answer = str(llm_result.get("answer") or "")
    stop_reason = "complete"
    log_id = record_log(
        db,
        request_id=request_id,
        project=project,
        question=question,
        answer=answer,
        grounded=grounded,
        confidence=confidence,
        stop_reason=stop_reason,
        supporting_memory_ids=support_mem_ids,
        supporting_module_ids=support_mod_ids,
        related_memory_ids=[int(m["id"]) for m in memories if m.get("id")],
        related_module_ids=[int(m["id"]) for m in modules if m.get("id")],
        user_id=user.id if user else None,
        source=source,
        latency_ms=latency_ms,
        error=str(llm_result.get("error") or "") or None,
    )

    return {
        "request_id": request_id,
        "project": project,
        "question": question,
        "intent": intent,
        "answer": answer,
        "grounded": grounded,
        "confidence": confidence,
        "supporting_memories": supporting_memories,
        "related_memories": memories,
        "supporting_modules": supporting_modules,
        "related_modules": related_modules,
        "unsupported_claims": list(llm_result.get("unsupported_claims") or []),
        "answer_structure": _answer_structure(db, question, answer, grounded, supporting_memories,
                                              supporting_modules, memories, llm_result),
        "metadata": {
            "llm": llm_result.get("llm"),
            "query_rewrite": rewrite_meta,
            "duration_ms": latency_ms,
            "timing": timing,
            "supporting_memory_count": len(support_mem_ids),
            "supporting_module_count": len(support_mod_ids),
            "dual_analyst": True,
        },
        "stop_reason": stop_reason,
        "errors": [],
        "log_id": log_id,
    }


def _prepare_search(
    *,
    db: Database,
    user: User | None,
    project: str,
    question: str,
    source: str,
    started: float,
    request_id: str,
) -> dict[str, Any]:
    """Validate + retrieve. Returns either an early result or working state."""
    timing: dict[str, int] = {}
    ensure_schema(db)

    try:
        project = validate_project(project or "")
    except ValidationError as exc:
        return {
            "early": _error_result(
                db=db,
                request_id=request_id,
                project=str(project or ""),
                question=question or "",
                user=user,
                source=source,
                started=started,
                stop_reason="invalid_request",
                errors=[str(exc)],
                timing=timing,
            )
        }

    question = (question or "").strip()
    if not question:
        return {
            "early": _error_result(
                db=db,
                request_id=request_id,
                project=project,
                question="",
                user=user,
                source=source,
                started=started,
                stop_reason="invalid_request",
                errors=["question is required"],
                timing=timing,
            )
        }

    if user is None:
        return {
            "early": _error_result(
                db=db,
                request_id=request_id,
                project=project,
                question=question,
                user=user,
                source=source,
                started=started,
                stop_reason="forbidden",
                errors=["Authentication required"],
                timing=timing,
            )
        }
    try:
        db.require_project_access(user, project)
    except Exception as exc:
        return {
            "early": _error_result(
                db=db,
                request_id=request_id,
                project=project,
                question=question,
                user=user,
                source=source,
                started=started,
                stop_reason="forbidden",
                errors=[str(exc)],
                timing=timing,
            )
        }

    intent = "general"
    search_query = question
    rewrite_meta: dict[str, Any] = {
        "query": question,
        "intent": intent,
        "llm_rewritten": False,
        "reason": "search_engine_skip_rewrite",
    }
    try:
        from central_brain.intelligence.context_pack import keyword_classify_intent

        intent, cats = keyword_classify_intent(question)
        rewrite_meta = {
            "query": question,
            "intent": intent,
            "categories": cats,
            "llm_rewritten": False,
            "reason": "search_engine_skip_rewrite",
        }
    except Exception:
        pass

    t_retrieve = time.monotonic()
    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_mem = pool.submit(
            cognitive_retrieve,
            db,
            search_query,
            project=project,
            user=user,
            limit=10,
            record_usage=True,
        )
        fut_mod = pool.submit(
            _retrieve_modules,
            db,
            search_query,
            project=project,
            user=user,
        )
        retrieved = fut_mem.result()
        modules = fut_mod.result()
    timing["retrieve_ms"] = int((time.monotonic() - t_retrieve) * 1000)
    memories = list(retrieved.get("memories") or [])

    if not memories and not modules:
        answer = "The project memory and modules do not establish this."
        latency_ms = int((time.monotonic() - started) * 1000)
        timing["total_ms"] = latency_ms
        log_id = record_log(
            db,
            request_id=request_id,
            project=project,
            question=question,
            answer=answer,
            grounded=False,
            confidence=0.2,
            stop_reason="no_evidence",
            related_memory_ids=[],
            related_module_ids=[],
            user_id=user.id if user else None,
            source=source,
            latency_ms=latency_ms,
        )
        return {
            "early": {
                "request_id": request_id,
                "project": project,
                "question": question,
                "intent": intent,
                "answer": answer,
                "grounded": False,
                "confidence": 0.2,
                "supporting_memories": [],
                "related_memories": [],
                "supporting_modules": [],
                "related_modules": [],
                "unsupported_claims": [],
                "metadata": {
                    "query_rewrite": rewrite_meta,
                    "duration_ms": latency_ms,
                    "timing": timing,
                },
                "stop_reason": "no_evidence",
                "errors": [],
                "log_id": log_id,
            }
        }

    return {
        "early": None,
        "project": project,
        "question": question,
        "intent": intent,
        "search_query": search_query,
        "rewrite_meta": rewrite_meta,
        "memories": memories,
        "modules": modules,
        "timing": timing,
    }


def _run_dual_analysts(
    *,
    question: str,
    project: str,
    intent: str,
    search_query: str,
    memories: list[dict[str, Any]],
    modules: list[dict[str, Any]],
    timing: dict[str, int],
    client: Any = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    mem_ctx = build_memories_only_context(
        project=project, intent=intent, memories=memories
    )
    mod_ctx = build_modules_only_context(
        project=project, intent=intent, modules=modules, query=search_query
    )
    mem_result: dict[str, Any] = _empty_analyst(kind="memories")
    mod_result: dict[str, Any] = _empty_analyst(kind="modules")
    t0 = time.monotonic()

    def _timed_mem() -> tuple[dict[str, Any], int]:
        t = time.monotonic()
        r = _call_memory_analyst(
            question=question, context=mem_ctx, project=project, client=client
        )
        return r, int((time.monotonic() - t) * 1000)

    def _timed_mod() -> tuple[dict[str, Any], int]:
        t = time.monotonic()
        r = _call_module_analyst(
            question=question, context=mod_ctx, project=project, client=client
        )
        return r, int((time.monotonic() - t) * 1000)

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_a = pool.submit(_timed_mem)
        fut_b = pool.submit(_timed_mod)
        for fut in as_completed([fut_a, fut_b]):
            if fut is fut_a:
                mem_result, timing["analyst_mem_ms"] = fut.result()
            else:
                mod_result, timing["analyst_mod_ms"] = fut.result()
    timing["analyst_parallel_ms"] = int((time.monotonic() - t0) * 1000)
    return mem_result, mod_result


def run_search_engine(
    *,
    db: Database,
    user: User | None,
    project: str,
    question: str,
    source: str = "api",
    http_client: Any = None,
) -> dict[str, Any]:
    """Full RAG over memories + modules; persists Q&A to search_engine_logs."""
    started = time.monotonic()
    request_id = str(uuid.uuid4())
    prep = _prepare_search(
        db=db,
        user=user,
        project=project,
        question=question,
        source=source,
        started=started,
        request_id=request_id,
    )
    if prep.get("early") is not None:
        return prep["early"]

    timing = prep["timing"]
    memories = prep["memories"]
    modules = prep["modules"]

    mem_analyst, mod_analyst = _run_dual_analysts(
        question=prep["question"],
        project=prep["project"],
        intent=prep["intent"],
        search_query=prep["search_query"],
        memories=memories,
        modules=modules,
        timing=timing,
        client=http_client,
    )

    t_synth = time.monotonic()
    llm_result = _call_search_engine_llm(
        question=prep["question"],
        project=prep["project"],
        client=http_client,
        memory_analyst=mem_analyst,
        module_analyst=mod_analyst,
    )
    timing["synth_ms"] = int((time.monotonic() - t_synth) * 1000)
    timing["llm_ms"] = timing.get("analyst_parallel_ms", 0) + timing["synth_ms"]

    return _finalize_result(
        db=db,
        user=user,
        request_id=request_id,
        project=prep["project"],
        question=prep["question"],
        intent=prep["intent"],
        source=source,
        started=started,
        timing=timing,
        rewrite_meta=prep["rewrite_meta"],
        memories=memories,
        modules=modules,
        llm_result=llm_result,
        memory_analyst=mem_analyst,
        module_analyst=mod_analyst,
    )


def iter_search_engine_events(
    *,
    db: Database,
    user: User | None,
    project: str,
    question: str,
    source: str = "ui",
    http_client: Any = None,
) -> Iterator[tuple[str, dict[str, Any]]]:
    """
    Yield (event_name, data) for SSE:
      stage | partial | delta | done | error
    """
    started = time.monotonic()
    request_id = str(uuid.uuid4())
    try:
        yield ("stage", {"stage": "retrieve", "message": "Retrieving memories and modules…"})
        prep = _prepare_search(
            db=db,
            user=user,
            project=project,
            question=question,
            source=source,
            started=started,
            request_id=request_id,
        )
        if prep.get("early") is not None:
            early = prep["early"]
            if early.get("stop_reason") in ("invalid_request", "forbidden", "no_evidence"):
                if early.get("stop_reason") == "no_evidence":
                    yield ("done", early)
                else:
                    yield (
                        "error",
                        {
                            "error": "; ".join(early.get("errors") or [early["stop_reason"]]),
                            "stop_reason": early.get("stop_reason"),
                            "result": early,
                        },
                    )
                return

        timing = prep["timing"]
        memories = prep["memories"]
        modules = prep["modules"]

        yield ("stage", {"stage": "analyze", "message": "Analyzing memories and modules in parallel…"})
        mem_analyst, mod_analyst = _run_dual_analysts(
            question=prep["question"],
            project=prep["project"],
            intent=prep["intent"],
            search_query=prep["search_query"],
            memories=memories,
            modules=modules,
            timing=timing,
            client=http_client,
        )
        if mem_analyst.get("notes"):
            yield (
                "partial",
                {"source": "memories", "notes": mem_analyst.get("notes") or ""},
            )
        if mod_analyst.get("notes"):
            yield (
                "partial",
                {"source": "modules", "notes": mod_analyst.get("notes") or ""},
            )

        yield ("stage", {"stage": "synthesize", "message": "Generating answer…"})

        from central_brain.intelligence.llm_judge import stream_chat_completion

        t_synth = time.monotonic()
        if not llm_api_key():
            llm_result = _call_search_engine_llm(
                question=prep["question"],
                project=prep["project"],
                client=http_client,
                memory_analyst=mem_analyst,
                module_analyst=mod_analyst,
            )
            if llm_result.get("answer"):
                yield ("delta", {"text": llm_result["answer"]})
        else:
            user_content = _synth_user_payload(
                question=prep["question"],
                memory_analyst=mem_analyst,
                module_analyst=mod_analyst,
            )
            buffer = ""
            visible = ""
            trailer_started = False
            try:
                for ev in stream_chat_completion(
                    messages=[
                        {"role": "system", "content": SEARCH_ENGINE_SYNTH_STREAM_SYSTEM},
                        {"role": "user", "content": user_content},
                    ],
                    model=llm_search_engine_model(),
                    timeout=llm_reason_timeout_sec(),
                    max_tokens=SYNTH_MAX_TOKENS,
                    client=http_client,
                    purpose="search_engine",
                    project=prep["project"] or "",
                    user_id=None,
                ):
                    if ev.get("type") != "delta":
                        continue
                    piece = str(ev.get("text") or "")
                    if not piece:
                        continue
                    buffer += piece
                    if trailer_started:
                        continue
                    m = _JSON_TRAILER_RE.search(buffer)
                    if m:
                        trailer_started = True
                        new_visible = buffer[: m.start()]
                        chunk = new_visible[len(visible) :]
                        visible = new_visible
                        if chunk:
                            yield ("delta", {"text": chunk})
                        continue
                    hold = 12
                    safe = buffer[:-hold] if len(buffer) > hold else ""
                    if len(safe) > len(visible):
                        chunk = safe[len(visible) :]
                        visible = safe
                        if chunk:
                            yield ("delta", {"text": chunk})
                answer, meta = _split_stream_answer(buffer)
                if not trailer_started and len(answer) > len(visible):
                    yield ("delta", {"text": answer[len(visible) :]})
                if not answer:
                    answer = "No answer produced."
                llm_result = {
                    "answer": answer,
                    "supporting_memory_ids": _parse_id_list(
                        meta.get("supporting_memory_ids")
                    ),
                    "supporting_module_ids": _parse_id_list(
                        meta.get("supporting_module_ids")
                    ),
                    "confidence": float(
                        meta.get("confidence")
                        if meta.get("confidence") is not None
                        else 0.5
                    ),
                    "grounded": bool(meta.get("grounded", False)),
                    "unsupported_claims": list(meta.get("unsupported_claims") or []),
                    "llm": True,
                }
            except Exception as exc:
                logger.warning(
                    "search_engine stream synth failed: %s", type(exc).__name__
                )
                llm_result = _call_search_engine_llm(
                    question=prep["question"],
                    project=prep["project"],
                    client=http_client,
                    memory_analyst=mem_analyst,
                    module_analyst=mod_analyst,
                )
                # If we already streamed nothing, send full answer as one delta
                if not visible and llm_result.get("answer"):
                    yield ("delta", {"text": llm_result["answer"]})

        timing["synth_ms"] = int((time.monotonic() - t_synth) * 1000)
        timing["llm_ms"] = timing.get("analyst_parallel_ms", 0) + timing["synth_ms"]

        result = _finalize_result(
            db=db,
            user=user,
            request_id=request_id,
            project=prep["project"],
            question=prep["question"],
            intent=prep["intent"],
            source=source,
            started=started,
            timing=timing,
            rewrite_meta=prep["rewrite_meta"],
            memories=memories,
            modules=modules,
            llm_result=llm_result,
            memory_analyst=mem_analyst,
            module_analyst=mod_analyst,
        )
        yield ("done", result)
    except Exception as exc:
        logger.exception("search_engine stream failed")
        yield (
            "error",
            {
                "error": str(exc) or type(exc).__name__,
                "stop_reason": "error",
            },
        )
