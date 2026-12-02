"""Per-token and per-IP rate limits using the Redis-or-fallback store."""

from __future__ import annotations

import os
from dataclasses import dataclass

from central_brain.runtime.backend import get_runtime_store


def _int_env(*names: str, default: int) -> int:
    for name in names:
        raw = (os.environ.get(name) or "").strip()
        if raw:
            try:
                return max(1, int(raw))
            except ValueError:
                continue
    return default


@dataclass(frozen=True)
class RateLimitSettings:
    # Generous defaults so normal MCP clients and the UI are not blocked.
    login_per_min: int = 60
    api_per_min: int = 600
    mcp_per_min: int = 1200

    @classmethod
    def from_env(cls) -> "RateLimitSettings":
        return cls(
            login_per_min=_int_env(
                "CENTRALBRAIN_RATE_LIMIT_LOGIN_PER_MIN",
                default=60,
            ),
            api_per_min=_int_env(
                "CENTRALBRAIN_RATE_LIMIT_API_PER_MIN",
                default=600,
            ),
            mcp_per_min=_int_env(
                "CENTRALBRAIN_RATE_LIMIT_MCP_PER_MIN",
                default=1200,
            ),
        )


class RateLimiter:
    def __init__(self, settings: RateLimitSettings | None = None) -> None:
        self.settings = settings or RateLimitSettings.from_env()

    def _limit_for(self, bucket: str) -> int:
        if bucket == "login":
            return self.settings.login_per_min
        if bucket == "mcp":
            return self.settings.mcp_per_min
        return self.settings.api_per_min

    def hit(self, bucket: str, identity: str) -> tuple[bool, int, int]:
        """Return (allowed, count, limit)."""
        limit = self._limit_for(bucket)
        key = f"rl:{bucket}:{identity}"
        count = get_runtime_store().incr(key, ttl_sec=60)
        return count <= limit, count, limit
