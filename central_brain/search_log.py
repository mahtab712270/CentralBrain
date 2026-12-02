"""Fail-open memory search access logging for admin analytics."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from central_brain.db.database import Database
    from central_brain.intelligence.abstention import Confidence
    from central_brain.models import Memory, User

logger = logging.getLogger(__name__)


def log_memory_search(
    db: Database,
    *,
    query: str,
    mode: str,
    project: str = "",
    category: str = "",
    memories: list[Memory] | None = None,
    latency_ms: int = 0,
    user: User | None = None,
    source: str = "api",
    error: str | None = None,
) -> None:
    """Record a search log row; never raise to the caller."""
    q = (query or "").strip()
    if not q:
        return
    try:
        mems = memories or []
        db.record_search_log(
            query=q,
            mode=mode or "hybrid",
            project=project or "",
            category=category or "",
            hit_count=len(mems),
            result_ids=[int(m.id) for m in mems if getattr(m, "id", None)],
            latency_ms=latency_ms,
            user_id=int(user.id) if user is not None else None,
            source=source,
            error=error,
        )
    except Exception:
        logger.debug("search log failed", exc_info=True)


def search_and_log(
    db: Database,
    *,
    query: str,
    project: str = "",
    category: str = "",
    limit: int = 10,
    user: User | None = None,
    mode: str = "hybrid",
    source: str = "api",
    as_of: str | None = None,
    ranker: str | None = None,
) -> list[Memory]:
    """Run db.search and always attempt to log (including on failure)."""
    t0 = time.perf_counter()
    memories: list[Memory] = []
    err: str | None = None
    try:
        memories = db.search(
            query,
            project=project,
            category=category,
            limit=limit,
            user=user,
            mode=mode,
            as_of=as_of or None,
            ranker=ranker or None,
        )
        return memories
    except Exception as exc:
        err = str(exc)[:200]
        raise
    finally:
        latency_ms = int((time.perf_counter() - t0) * 1000)
        log_memory_search(
            db,
            query=query,
            mode=mode,
            project=project,
            category=category,
            memories=memories,
            latency_ms=latency_ms,
            user=user,
            source=source,
            error=err,
        )


def search_with_confidence(
    db: Database,
    *,
    query: str,
    project: str = "",
    category: str = "",
    limit: int = 10,
    user: User | None = None,
    mode: str = "hybrid",
    source: str = "api",
    as_of: str | None = None,
    ranker: str | None = None,
) -> tuple[list[Memory], list[Memory], Confidence]:
    """User-facing search (2.2.0): (answers, low_confidence_hits, confidence).

    When the result is not confident, ``answers`` is empty and the weak hits are
    returned separately (flagged by the caller), so nothing weak is presented as
    an answer. The search log records only the answers.
    """
    from central_brain.intelligence import abstention

    cfg = abstention.settings()
    t0 = time.perf_counter()
    hits: list[Memory] = []
    answers: list[Memory] = []
    err: str | None = None
    try:
        hits = db.search(
            query,
            project=project,
            category=category,
            limit=limit,
            user=user,
            mode=mode,
            as_of=as_of or None,
            ranker=ranker or None,
        )
        conf = abstention.assess(
            db, query, hits, project=project, category=category, user=user, as_of=as_of, cfg=cfg
        )
        answers, low = abstention.split_results(hits, conf, cfg)
        return answers, low, conf
    except Exception as exc:
        err = str(exc)[:200]
        raise
    finally:
        latency_ms = int((time.perf_counter() - t0) * 1000)
        log_memory_search(
            db,
            query=query,
            mode=mode,
            project=project,
            category=category,
            memories=answers,
            latency_ms=latency_ms,
            user=user,
            source=source,
            error=err,
        )
