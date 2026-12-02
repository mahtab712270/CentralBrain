"""Shared HTTP helpers for API connectors (read-only GETs, 429/Retry-After backoff)."""

from __future__ import annotations

import time
from typing import Any

import httpx

from central_brain.capabilities.connectors.base import RetryAfter, with_backoff

USER_AGENT = "CentralBrain-connector/1 (read-only)"


class ApiError(Exception):
    """A non-retryable API failure. The message never contains credentials."""


def _retry_seconds(resp: httpx.Response) -> float | None:
    ra = resp.headers.get("retry-after")
    if ra:
        try:
            return float(ra)
        except ValueError:
            return None
    reset = resp.headers.get("x-ratelimit-reset")
    if reset and resp.headers.get("x-ratelimit-remaining") == "0":
        try:
            return max(1.0, float(reset) - time.time())
        except ValueError:
            return None
    return None


def get(client: httpx.Client, url: str, *, headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None, sleep=time.sleep, retries: int = 5) -> httpx.Response:
    def once() -> httpx.Response:
        try:
            resp = client.get(url, headers=headers, params=params)
        except httpx.TransportError as exc:
            raise RetryAfter(None) from exc
        if resp.status_code == 429 or resp.status_code in (502, 503, 504) or (
            resp.status_code == 403 and resp.headers.get("x-ratelimit-remaining") == "0"
        ):
            raise RetryAfter(_retry_seconds(resp))
        if resp.status_code >= 400:
            raise ApiError(f"HTTP {resp.status_code} from {httpx.URL(url).host}")
        return resp

    try:
        return with_backoff(once, retries=retries, sleep=sleep)
    except RetryAfter as exc:
        raise ApiError(f"rate limited or unavailable: {httpx.URL(url).host}") from exc
