"""Optional short-lived search cache. A miss is safer than a cross-client hit.

Keys include user id, allow-list, query, as_of, ranker, and a content version.
Values are result ids and scores only — never memory text or tokens.
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Iterable

from central_brain.runtime.backend import get_runtime_store


def _ttl() -> int:
    raw = (
        os.environ.get("CENTRALBRAIN_SEARCH_CACHE_TTL_SEC")
        or "30"
    )
    try:
        return max(0, int(raw))
    except ValueError:
        return 30


def make_key(
    *,
    user_id: int | None,
    projects: Iterable[str] | None,
    query: str,
    as_of: str = "",
    ranker: str = "",
    content_version: str = "",
    mode: str = "",
) -> str:
    allow = ",".join(sorted(projects)) if projects is not None else "*"
    raw = json.dumps(
        {
            "u": user_id,
            "p": allow,
            "q": query,
            "as_of": as_of or "",
            "ranker": ranker or "",
            "cv": content_version or "",
            "mode": mode or "",
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return f"search:{digest}"


def get_cached(key: str) -> Any | None:
    if _ttl() <= 0:
        return None
    return get_runtime_store().get(key)


def set_cached(key: str, value: Any) -> None:
    ttl = _ttl()
    if ttl <= 0:
        return
    get_runtime_store().set(key, value, ttl_sec=ttl)
