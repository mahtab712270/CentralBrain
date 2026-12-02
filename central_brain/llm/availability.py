"""Cached LLM reachability with a short connect timeout and failure backoff."""

from __future__ import annotations

import logging
import os
import threading
import time
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

DEFAULT_CONNECT_TIMEOUT_SEC = 2.0
DEFAULT_INITIAL_BACKOFF_SEC = 5.0
DEFAULT_MAX_BACKOFF_SEC = 60.0
DEFAULT_SUCCESS_CACHE_SEC = 15.0

_UNREACHABLE_EXC = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.WriteTimeout,
    httpx.PoolTimeout,
)

_lock = threading.Lock()
_state: str | None = None  # "up", "down", or None
_state_until = 0.0
_backoff = DEFAULT_INITIAL_BACKOFF_SEC
_last_reason = ""


def reset_llm_availability() -> None:
    """Clear cached reachability (for tests and after an explicit reconnect)."""
    global _state, _state_until, _backoff, _last_reason
    with _lock:
        _state = None
        _state_until = 0.0
        _backoff = DEFAULT_INITIAL_BACKOFF_SEC
        _last_reason = ""


def llm_connect_timeout_sec() -> float:
    raw = (os.environ.get("MEMORY_LLM_CONNECT_TIMEOUT_SEC") or "").strip()
    if not raw:
        return DEFAULT_CONNECT_TIMEOUT_SEC
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_CONNECT_TIMEOUT_SEC
    return value if value > 0 else DEFAULT_CONNECT_TIMEOUT_SEC


def llm_http_timeout(timeout: float | None = None) -> httpx.Timeout:
    """Generation budget `timeout` with a short connect phase."""
    from central_brain.intelligence.llm_judge import llm_timeout_sec

    total = timeout if timeout is not None else llm_timeout_sec()
    connect = llm_connect_timeout_sec()
    return httpx.Timeout(total, connect=min(connect, total))


def is_llm_transport_error(exc: BaseException) -> bool:
    return isinstance(exc, _UNREACHABLE_EXC)


def mark_llm_success() -> None:
    global _state, _state_until, _backoff, _last_reason
    with _lock:
        _state = "up"
        _state_until = time.monotonic() + DEFAULT_SUCCESS_CACHE_SEC
        _backoff = DEFAULT_INITIAL_BACKOFF_SEC
        _last_reason = ""


def mark_llm_unreachable(reason: str = "") -> None:
    global _state, _state_until, _backoff, _last_reason
    with _lock:
        _state = "down"
        _state_until = time.monotonic() + _backoff
        _last_reason = reason or "unreachable"
        logger.warning(
            "LLM marked unreachable (%s); skipping LLM calls for %.1fs",
            _last_reason,
            _backoff,
        )
        _backoff = min(_backoff * 2.0, DEFAULT_MAX_BACKOFF_SEC)


def llm_is_available(*, probe: bool = True) -> bool:
    """False when no API key is set or the LLM was recently unreachable."""
    from central_brain.intelligence.llm_judge import llm_api_configured

    if not llm_api_configured():
        return False
    now = time.monotonic()
    with _lock:
        if now < _state_until:
            return _state == "up"
    if not probe:
        return True
    if _probe():
        mark_llm_success()
        return True
    mark_llm_unreachable("probe_failed")
    return False


def _probe() -> bool:
    from central_brain.intelligence.llm_judge import llm_api_key, llm_base_url

    base = (llm_base_url() or "").rstrip("/")
    if not base:
        return False
    url = f"{base}/models"
    timeout = httpx.Timeout(llm_connect_timeout_sec())
    headers: dict[str, str] = {}
    key = llm_api_key()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        with httpx.Client(timeout=timeout) as http:
            http.get(url, headers=headers)
        return True
    except httpx.HTTPStatusError:
        # Any HTTP response means the server is reachable.
        return True
    except httpx.RequestError:
        return False
    except Exception:
        return _tcp_probe(base)


def _tcp_probe(base_url: str) -> bool:
    parsed = urlparse(base_url)
    host = parsed.hostname
    if not host:
        return False
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        with httpx.Client(timeout=httpx.Timeout(llm_connect_timeout_sec())) as http:
            http.get(f"{parsed.scheme or 'http'}://{host}:{port}/")
        return True
    except httpx.HTTPStatusError:
        return True
    except httpx.RequestError:
        return False


def availability_snapshot() -> dict[str, object]:
    with _lock:
        remaining = max(0.0, _state_until - time.monotonic())
        return {
            "state": _state,
            "remaining_sec": remaining,
            "backoff_sec": _backoff,
            "reason": _last_reason,
        }
