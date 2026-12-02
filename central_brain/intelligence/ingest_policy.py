"""Phase 4 ingest policy: env flags, debounce, and in-process dedupe."""

from __future__ import annotations

import hashlib
import os
import threading
import time
from typing import Any

from central_brain.models import normalize_memory_content


def _env_bool(name: str, default: bool = False) -> bool:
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


def conversation_monitor_enabled() -> bool:
    return _env_bool("MEMORY_CONVERSATION_MONITOR", False)


def extraction_mode() -> str:
    raw = (os.environ.get("MEMORY_EXTRACT_MODE") or "draft_only").strip().lower()
    if raw in ("draft_only", "auto_safe", "off"):
        return raw
    return "draft_only"


def extract_min_importance() -> int:
    return max(1, min(5, _env_int("MEMORY_EXTRACT_MIN_IMPORTANCE", 3)))


def extract_max_candidates() -> int:
    return max(1, _env_int("MEMORY_EXTRACT_MAX_CANDIDATES", 5))


def extract_debounce_sec() -> float:
    return max(0.0, float(_env_int("MEMORY_EXTRACT_DEBOUNCE_SEC", 30)))


def extract_use_llm() -> bool:
    """True when MEMORY_EXTRACT_USE_LLM is set, else default true if API key present."""
    raw = (os.environ.get("MEMORY_EXTRACT_USE_LLM") or "").strip().lower()
    if raw:
        return raw in ("1", "true", "yes", "on")
    key = (os.environ.get("MEMORY_LLM_API_KEY") or "").strip()
    return bool(key)


def auto_enrich_enabled() -> bool:
    """Master switch for context/search evaluation (+ optional reason on search)."""
    return _env_bool("MEMORY_AUTO_ENRICH", False)


def auto_reason_on_search() -> bool:
    """When enrich is on, attach run_reason to memory_search /api/search if project set."""
    return _env_bool("MEMORY_AUTO_REASON_ON_SEARCH", False)


def policy_snapshot() -> dict[str, Any]:
    from central_brain.intelligence.context_pack import (
        context_compress_enabled,
        context_token_budget,
        query_rewrite_enabled,
    )
    from central_brain.intelligence.llm_judge import llm_api_configured

    raw_curate = (os.environ.get("MEMORY_AI_CURATE") or "").strip().lower()
    curate_on = (
        raw_curate in ("1", "true", "yes", "on")
        if raw_curate
        else llm_api_configured()
    )
    return {
        "monitoring_enabled": conversation_monitor_enabled(),
        "extraction_mode": extraction_mode(),
        "min_importance": extract_min_importance(),
        "max_candidates": extract_max_candidates(),
        "debounce_sec": extract_debounce_sec(),
        "extract_use_llm": extract_use_llm(),
        "auto_enrich": auto_enrich_enabled(),
        "auto_reason_on_search": auto_reason_on_search(),
        "ai_query_rewrite": query_rewrite_enabled(),
        "ai_context_compress": context_compress_enabled(),
        "ai_context_token_budget": context_token_budget(),
        "ai_curate": curate_on,
    }


_lock = threading.Lock()
_last_ingest: dict[tuple[str, str], float] = {}
_seen_hashes: dict[tuple[str, str, str], float] = {}
_last_reason: dict[tuple[str, str, str], float] = {}


def content_hash(content: str) -> str:
    norm = normalize_memory_content(content)
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def clear_policy_caches() -> None:
    """Test helper: reset in-process debounce/dedupe maps."""
    with _lock:
        _last_ingest.clear()
        _seen_hashes.clear()
        _last_reason.clear()


def check_reason_debounce(
    user_id: str | int,
    project: str,
    question: str,
) -> tuple[bool, str]:
    """Return (allowed, reason). Debounce auto-reason by user+project+question hash."""
    window = extract_debounce_sec()
    if window <= 0:
        return True, ""
    h = content_hash(question)
    key = (str(user_id), project.strip(), h)
    now = time.monotonic()
    with _lock:
        last = _last_reason.get(key)
        if last is not None and (now - last) < window:
            remaining = window - (now - last)
            return False, f"reason_debounced: wait {remaining:.1f}s"
        _last_reason[key] = now
        stale = [k for k, t in _last_reason.items() if now - t > window * 4]
        for k in stale:
            _last_reason.pop(k, None)
    return True, ""


def check_debounce(project: str, session_id: str) -> tuple[bool, str]:
    """Return (allowed, reason). Empty session_id skips debounce."""
    sid = (session_id or "").strip()
    if not sid:
        return True, ""
    window = extract_debounce_sec()
    if window <= 0:
        return True, ""
    key = (project.strip(), sid)
    now = time.monotonic()
    with _lock:
        last = _last_ingest.get(key)
        if last is not None and (now - last) < window:
            remaining = window - (now - last)
            return False, f"debounced: wait {remaining:.1f}s for session '{sid}'"
        _last_ingest[key] = now
        # prune old entries
        stale = [k for k, t in _last_ingest.items() if now - t > window * 4]
        for k in stale:
            _last_ingest.pop(k, None)
    return True, ""


def mark_seen(project: str, session_id: str, content: str) -> bool:
    """Return True if content is new (not seen); False if duplicate within TTL."""
    sid = (session_id or "").strip() or "_"
    h = content_hash(content)
    key = (project.strip(), sid, h)
    window = max(extract_debounce_sec(), 60.0)
    now = time.monotonic()
    with _lock:
        # prune
        stale = [k for k, t in _seen_hashes.items() if now - t > window * 4]
        for k in stale:
            _seen_hashes.pop(k, None)
        if key in _seen_hashes and (now - _seen_hashes[key]) < window:
            return False
        _seen_hashes[key] = now
        return True


def was_seen(project: str, session_id: str, content: str) -> bool:
    sid = (session_id or "").strip() or "_"
    h = content_hash(content)
    key = (project.strip(), sid, h)
    window = max(extract_debounce_sec(), 60.0)
    now = time.monotonic()
    with _lock:
        t = _seen_hashes.get(key)
        return t is not None and (now - t) < window
