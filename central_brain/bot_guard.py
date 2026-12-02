"""Phase 11.2: per-bot rate limits and tool allow-list (fixed windows in the runtime store)."""

from __future__ import annotations

import logging
import time
from typing import Any

from central_brain.models import ForbiddenError, User
from central_brain.rbac import PROJECT_SCOPE, Permission, record_denial

logger = logging.getLogger(__name__)

_SEARCH_WINDOW = 60
_WRITE_WINDOW = 3600


def _bucket(perm: Permission) -> str | None:
    scope = PROJECT_SCOPE.get(perm)
    if scope == "read":
        return "search"
    if scope in ("write", "admin"):
        return "writes"
    return None


def make_guard(db: Any):
    def guard(user: User, perm: Permission, name: str, surface: str) -> None:
        limits = db.bot_limits(user)
        tools = limits.get("tools")
        if surface == "mcp" and tools and name not in tools:
            record_denial(user, permission=perm.value, reason=f"tool_not_allowed:{name}", allowed=False)
            raise ForbiddenError(f"Forbidden: tool '{name}' is not on this bot's allow-list")
        bucket = _bucket(perm)
        if bucket is None:
            return
        if bucket == "search":
            window, limit, label = _SEARCH_WINDOW, int(limits["search_per_min"]), "per minute"
        else:
            window, limit, label = _WRITE_WINDOW, int(limits["writes_per_hour"]), "per hour"
        from central_brain.runtime.backend import get_runtime_store

        slot = int(time.time() // window)
        count = get_runtime_store().incr(f"bot:{bucket}:{user.id}:{slot}", ttl_sec=window + 5)
        if count > limit:
            if count == limit + 1:
                record_denial(user, permission=perm.value, reason=f"limit:{bucket}", allowed=False)
            raise ForbiddenError(f"Rate limit: this bot may make {limit} {bucket} calls {label}")

    return guard
