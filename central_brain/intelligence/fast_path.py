"""Phase 11.0: bot fast search path.

Bots (``service`` users) call memory_search / memory_context / /api/search in tight
loops. For them the optional LLM query rewrite, the per-result rule evaluations, the
cognitive reason step and LLM context compression add seconds per call and are not
used by agents. The fast path skips those extras only; ACL checks, retrieval,
abstention and the payload contract are unchanged. Payloads gain ``fast_path: true``.

``CENTRALBRAIN_BOT_FAST_SEARCH`` (default on) — set ``0``/``false``/``off`` to give
bots the full (slow) enrichment again.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any

from central_brain.models import User

logger = logging.getLogger(__name__)

_OFF = ("0", "false", "no", "off")


def bot_fast_search_enabled() -> bool:
    raw = (os.environ.get("CENTRALBRAIN_BOT_FAST_SEARCH") or "").strip().lower()
    return raw not in _OFF


def use_fast_path(user: User | None) -> bool:
    """True when this caller should get the fast (no-LLM, no-evaluation) search."""
    return bool(user is not None and user.is_service and bot_fast_search_enabled())


def embed_prewarm_enabled() -> bool:
    raw = (os.environ.get("CENTRALBRAIN_EMBED_PREWARM") or "").strip().lower()
    return raw not in _OFF


def start_embedding_prewarm(database: Any) -> threading.Thread | None:
    """Load the embedding model in a background thread so the first search is not cold."""
    if not embed_prewarm_enabled():
        return None
    svc = getattr(database, "embeddings", None)
    warm = getattr(svc, "warm_up", None)
    if warm is None:
        return None

    def _run() -> None:
        ok = warm()
        logger.info("embedding pre-warm %s", "done" if ok else "failed")
        try:  # Phase 13.1: the r2 reranker model too (fails open; search falls back to RRF)
            from central_brain.intelligence import retrieval2
            from central_brain.intelligence.ranking import ranker_name

            if ranker_name() == "r2":
                logger.info("reranker pre-warm %s", "done" if retrieval2.warm_up() else "failed")
        except Exception as exc:  # noqa: BLE001
            logger.warning("reranker pre-warm failed: %s", type(exc).__name__)

    t = threading.Thread(target=_run, name="cb-embed-prewarm", daemon=True)
    t.start()
    return t
