"""Persist and list Search Engine Q&A logs via Database.connect()."""

from __future__ import annotations

import json
import logging
from typing import Any

from central_brain.db.database import Database, utc_now
from central_brain.models import ForbiddenError, User, ValidationError, contains_secrets
from central_brain.search_engine.schema import ensure_schema

logger = logging.getLogger(__name__)

SOURCES = frozenset({"mcp", "ui", "api"})
QUESTION_MAX = 2000
ANSWER_MAX = 8000
IDS_MAX = 50


def _sanitize_text(text: str, *, max_len: int, empty_ok: bool = False) -> str:
    raw = (text or "").strip()
    if not raw:
        if empty_ok:
            return ""
        raise ValidationError("text must not be empty")
    if contains_secrets(raw):
        return "[redacted]"
    if len(raw) > max_len:
        return raw[:max_len]
    return raw


def _ids(values: list[int] | None) -> list[int]:
    out: list[int] = []
    for v in values or []:
        try:
            i = int(v)
        except (TypeError, ValueError):
            continue
        if i > 0:
            out.append(i)
    return out[:IDS_MAX]


def record_log(
    db: Database,
    *,
    request_id: str,
    project: str,
    question: str,
    answer: str,
    grounded: bool,
    confidence: float,
    stop_reason: str = "",
    supporting_memory_ids: list[int] | None = None,
    supporting_module_ids: list[int] | None = None,
    related_memory_ids: list[int] | None = None,
    related_module_ids: list[int] | None = None,
    user_id: int | None = None,
    source: str = "api",
    latency_ms: int = 0,
    error: str | None = None,
) -> int | None:
    """Insert one Q&A log row. Fail-open: returns None on error."""
    try:
        ensure_schema(db)
        source = (source or "api").strip().lower()
        if source not in SOURCES:
            source = "api"
        q = _sanitize_text(question, max_len=QUESTION_MAX)
        a = _sanitize_text(answer or "", max_len=ANSWER_MAX, empty_ok=True)
        conf = max(0.0, min(1.0, float(confidence or 0)))
        err = (error or "").strip()[:500] or None
        now = utc_now()
        with db.connect() as conn:
            row = conn.execute(
                """
                INSERT INTO search_engine_logs (
                  request_id, project, question, answer, grounded, confidence,
                  stop_reason, supporting_memory_ids, supporting_module_ids,
                  related_memory_ids, related_module_ids, user_id, source,
                  latency_ms, error, created_at
                ) VALUES (
                  %s, %s, %s, %s, %s, %s, %s,
                  %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb,
                  %s, %s, %s, %s, %s
                )
                RETURNING id
                """,
                (
                    (request_id or "")[:64],
                    (project or "").strip(),
                    q,
                    a,
                    bool(grounded),
                    conf,
                    (stop_reason or "")[:64],
                    json.dumps(_ids(supporting_memory_ids)),
                    json.dumps(_ids(supporting_module_ids)),
                    json.dumps(_ids(related_memory_ids)),
                    json.dumps(_ids(related_module_ids)),
                    user_id,
                    source,
                    max(0, int(latency_ms)),
                    err,
                    now,
                ),
            ).fetchone()
            conn.commit()
        return int(row["id"]) if row else None
    except Exception:
        logger.warning("search_engine record_log failed", exc_info=True)
        return None


def _row_to_log(r: Any) -> dict[str, Any]:
    return {
        "id": int(r["id"]),
        "request_id": r["request_id"],
        "project": r["project"],
        "question": r["question"],
        "answer": r["answer"],
        "grounded": bool(r["grounded"]),
        "confidence": float(r["confidence"] or 0),
        "stop_reason": r["stop_reason"] or "",
        "supporting_memory_ids": list(r["supporting_memory_ids"] or []),
        "supporting_module_ids": list(r["supporting_module_ids"] or []),
        "related_memory_ids": list(r["related_memory_ids"] or []),
        "related_module_ids": list(r["related_module_ids"] or []),
        "user_id": r["user_id"],
        "source": r["source"],
        "latency_ms": int(r["latency_ms"] or 0),
        "error": r["error"],
        "created_at": r["created_at"],
    }


def get_log(
    db: Database,
    log_id: int,
    *,
    user: User | None,
) -> dict[str, Any] | None:
    """Fetch one Q&A log by id. Enforces project ACL. Returns None if missing."""
    ensure_schema(db)
    log_id = int(log_id)
    with db.connect() as conn:
        row = conn.execute(
            """
            SELECT id, request_id, project, question, answer, grounded, confidence,
                   stop_reason, supporting_memory_ids, supporting_module_ids,
                   related_memory_ids, related_module_ids, user_id, source,
                   latency_ms, error, created_at
            FROM search_engine_logs
            WHERE id = %s
            """,
            (log_id,),
        ).fetchone()
    if not row:
        return None
    log = _row_to_log(row)
    if user is None:
        raise ForbiddenError("Authentication required")
    db.require_project_access(user, str(log["project"] or ""))
    return log


def hydrate_log_result(
    db: Database,
    log: dict[str, Any],
    *,
    user: User | None,
) -> dict[str, Any]:
    """Shape a stored log like a search-engine result for the Latest result UI."""
    from central_brain.search_engine.context import module_summary_dict

    if user is None:
        raise ForbiddenError("Authentication required")
    mem_ids = _ids(list(log.get("supporting_memory_ids") or []))
    mod_ids = _ids(list(log.get("supporting_module_ids") or []))
    supporting_memories: list[dict[str, Any]] = []
    for mid in mem_ids:
        try:
            mem = db.require_memory_access(user, mid)
            if mem is None:
                continue
            supporting_memories.append(mem.to_dict())
        except Exception:
            continue
    supporting_modules: list[dict[str, Any]] = []
    for mid in mod_ids:
        try:
            mod = db.get_module(mid)
            if mod is None:
                continue
            db.require_project_access(user, mod.project)
            supporting_modules.append(module_summary_dict(mod.to_dict()))
        except Exception:
            continue
    return {
        "log_id": log.get("id"),
        "request_id": log.get("request_id"),
        "project": log.get("project"),
        "question": log.get("question"),
        "answer": log.get("answer"),
        "grounded": bool(log.get("grounded")),
        "confidence": float(log.get("confidence") or 0),
        "supporting_memory_ids": [m["id"] for m in supporting_memories],
        "supporting_module_ids": [m["id"] for m in supporting_modules],
        "supporting_memories": supporting_memories,
        "supporting_modules": supporting_modules,
        "stop_reason": log.get("stop_reason") or "complete",
        "source": log.get("source"),
        "created_at": log.get("created_at"),
        "metadata": {"from_log": True},
    }


def list_logs(
    db: Database,
    *,
    user: User | None,
    project: str,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Recent Q&A logs for a project (ACL via require_project_access)."""
    ensure_schema(db)
    project = (project or "").strip()
    if not project:
        return []
    if user is None:
        raise ForbiddenError("Authentication required")
    db.require_project_access(user, project)
    limit = max(1, min(int(limit), 100))
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT id, request_id, project, question, answer, grounded, confidence,
                   stop_reason, supporting_memory_ids, supporting_module_ids,
                   related_memory_ids, related_module_ids, user_id, source,
                   latency_ms, error, created_at
            FROM search_engine_logs
            WHERE project = %s
            ORDER BY created_at DESC, id DESC
            LIMIT %s
            """,
            (project, limit),
        ).fetchall()
    return [_row_to_log(r) for r in rows]
