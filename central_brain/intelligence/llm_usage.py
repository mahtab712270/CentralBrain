"""Fail-open LLM token usage logging helpers."""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def estimate_tokens_from_text(*parts: str) -> int:
    """Rough token estimate when provider omits usage (~4 chars/token)."""
    total_chars = sum(len(p or "") for p in parts)
    return max(0, total_chars // 4)


def parse_openai_usage(data: dict[str, Any] | None) -> dict[str, Any]:
    """
    Extract usage from an OpenAI-compatible chat/completions JSON body.
    Returns {prompt_tokens, completion_tokens, total_tokens, estimated}.
    """
    usage = (data or {}).get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "estimated": True,
        }
    try:
        prompt = int(usage.get("prompt_tokens") or 0)
    except (TypeError, ValueError):
        prompt = 0
    try:
        completion = int(usage.get("completion_tokens") or 0)
    except (TypeError, ValueError):
        completion = 0
    try:
        total = int(usage.get("total_tokens") or 0)
    except (TypeError, ValueError):
        total = 0
    if total <= 0:
        total = max(0, prompt + completion)
    estimated = prompt <= 0 and completion <= 0 and total <= 0
    return {
        "prompt_tokens": max(0, prompt),
        "completion_tokens": max(0, completion),
        "total_tokens": max(0, total),
        "estimated": estimated,
    }


def _resolve_db(db: Any = None) -> Any:
    if db is not None:
        return db
    try:
        from central_brain.server import get_db

        return get_db()
    except Exception:
        return None


def record_llm_usage_fail_open(
    *,
    purpose: str,
    model: str = "",
    project: str = "",
    user_id: int | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    estimated: bool = False,
    latency_ms: int = 0,
    ok: bool = True,
    error: str | None = None,
    db: Any = None,
) -> None:
    """Insert usage row; never raise to callers."""
    try:
        database = _resolve_db(db)
        if database is None:
            return
        database.record_llm_usage(
            purpose=purpose,
            model=model,
            project=project,
            user_id=user_id,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            estimated=estimated,
            latency_ms=latency_ms,
            ok=ok,
            error=error,
        )
    except Exception as exc:
        logger.debug("llm usage log skipped: %s", type(exc).__name__)
