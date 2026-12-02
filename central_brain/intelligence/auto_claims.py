"""Auto-run claim enrichment (scope / stability / evidence kind) plus upkeep steps.

Triggers: memory writes (Database write listener), memory page views while the
claim is unchecked, the per-memory Auto-fill button, and a periodic
``pending_only`` reprocess job. All of them reuse the reprocess step handlers,
so the same guards apply: only empty/default fields are filled (never evidence
on developer_confirmed rows), LLM evidence is capped at code_change, and
conflicts only open links / drafts (never auto-supersede). ``claims_checked_hash``
limits the LLM to one call per distinct content version unless forced.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from typing import TYPE_CHECKING, Any

from central_brain.intelligence import reprocess

if TYPE_CHECKING:
    from central_brain.db.database import Database

logger = logging.getLogger(__name__)

AUTO_ORDER = ("backfill", "embeddings", "llm_enrich", "conflicts", "quality")
DEFAULT_STEPS = ("llm_enrich", "embeddings", "conflicts", "quality")
VIEW_COOLDOWN_SEC = 600.0
IGNORED_KINDS = frozenset({"status", "superseded"})
IGNORED_PREFIXES = ("reprocess", "auto_claims")


def _env_bool(name: str, default: bool) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


def enabled() -> bool:
    return _env_bool("MEMORY_AUTO_CLAIMS", True)


def on_save_enabled() -> bool:
    return enabled() and _env_bool("MEMORY_AUTO_CLAIMS_ON_SAVE", True)


def on_view_enabled() -> bool:
    return enabled() and _env_bool("MEMORY_AUTO_CLAIMS_ON_VIEW", True)


def interval_hours() -> float:
    return max(0.0, _env_float("MEMORY_AUTO_CLAIMS_INTERVAL_HOURS", 24.0))


def delay_sec() -> float:
    return max(0.0, _env_float("MEMORY_AUTO_CLAIMS_DELAY_SEC", 5.0))


def steps() -> list[str]:
    raw = (os.environ.get("MEMORY_AUTO_CLAIMS_STEPS") or "").strip()
    chosen = {s.strip().lower() for s in raw.split(",") if s.strip()} if raw else set(DEFAULT_STEPS)
    return [s for s in AUTO_ORDER if s in chosen]


# --- Enricher (overridable in tests) ---

_enricher: reprocess.EnricherProtocol | None = None


def set_enricher(enricher: reprocess.EnricherProtocol | None) -> None:
    global _enricher
    _enricher = enricher


def llm_available() -> bool:
    return _enricher is not None or reprocess.LlmEnricher.available()


# --- Run one memory ---


def run_for_memory(
    db: Database,
    mid: int,
    *,
    force: bool = False,
    actor_id: int | None = None,
    step_list: list[str] | None = None,
) -> dict[str, dict[str, str]]:
    """Run the auto steps for one memory; returns {step: {outcome, detail}}."""
    mem = db.get(int(mid))
    if mem is None or mem.status != "active":
        return {}
    ctx: dict[str, Any] = {"actor_id": actor_id, "force": force}
    results: dict[str, dict[str, str]] = {}
    for step in step_list or steps():
        if step == "llm_enrich":
            if not llm_available():
                results[step] = {"outcome": "skipped", "detail": "LLM not configured (MEMORY_LLM_API_KEY)"}
                continue
            ctx["enricher"] = _enricher or reprocess.LlmEnricher(db)
        ctx.pop("detail", None)
        try:
            outcome = reprocess.STEP_HANDLERS[step](db, int(mid), False, ctx)
        except Exception as exc:
            logger.warning("auto_claims %s #%s failed: %s", step, mid, type(exc).__name__)
            outcome = "failed"
            ctx["detail"] = f"{type(exc).__name__}: {exc}"[:200]
        results[step] = {"outcome": outcome, "detail": str(ctx.get("detail") or "")}
    return results


def summarize(results: dict[str, dict[str, str]]) -> str:
    if not results:
        return "Nothing to do (memory is not active)."
    parts = []
    for step, r in results.items():
        detail = f" ({r['detail']})" if r.get("detail") else ""
        parts.append(f"{step}: {r['outcome']}{detail}")
    return "; ".join(parts)


# --- Debounced background queue ---

_cond = threading.Condition()
_due: dict[int, float] = {}
_running: set[int] = set()
_view_attempts: dict[int, float] = {}
_worker: threading.Thread | None = None
_worker_db: Database | None = None


def enqueue(db: Database, mid: int, *, delay: float | None = None) -> None:
    global _worker, _worker_db
    wait = delay_sec() if delay is None else delay
    with _cond:
        _worker_db = db
        _due[int(mid)] = time.monotonic() + wait
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_worker_loop, name="auto-claims", daemon=True)
            _worker.start()
        _cond.notify_all()


def pending(mid: int) -> bool:
    with _cond:
        return int(mid) in _due or int(mid) in _running


def _take_ready(now: float, *, all_due: bool = False) -> list[int]:
    ready = [m for m, t in _due.items() if all_due or t <= now]
    for m in ready:
        _due.pop(m, None)
        _running.add(m)
    return ready


def _process(db: Database, ids: list[int]) -> None:
    for mid in ids:
        try:
            run_for_memory(db, mid)
        except Exception:
            logger.exception("auto_claims run for #%s crashed", mid)
        finally:
            with _cond:
                _running.discard(mid)


def _worker_loop() -> None:
    while True:
        with _cond:
            while not _due:
                _cond.wait()
            now = time.monotonic()
            ready = _take_ready(now)
            if not ready:
                _cond.wait(timeout=max(0.05, min(_due.values()) - now))
                continue
            db = _worker_db
        if db is not None:
            _process(db, ready)


def drain(db: Database) -> int:
    """Synchronously run everything queued, ignoring the debounce (tests / shutdown)."""
    with _cond:
        ready = _take_ready(time.monotonic(), all_due=True)
    _process(db, ready)
    return len(ready)


def reset() -> None:
    with _cond:
        _due.clear()
        _running.clear()
        _view_attempts.clear()


# --- Triggers ---


def on_write(db: Database, mid: int, change_kind: str) -> None:
    if not on_save_enabled():
        return
    kind = (change_kind or "").lower()
    if kind in IGNORED_KINDS or kind.startswith(IGNORED_PREFIXES):
        return
    enqueue(db, mid)


def install(db: Database) -> None:
    """Register the write listener on this Database (idempotent)."""
    listener = getattr(db, "_auto_claims_listener", None)
    if listener is None:
        def listener(mid: int, change_kind: str) -> None:
            on_write(db, mid, change_kind)

        db._auto_claims_listener = listener  # type: ignore[attr-defined]
    db.add_write_listener(listener)


def maybe_enqueue_on_view(db: Database, mid: int) -> bool:
    """Queue an unchecked active memory once per cooldown; True if queued or running."""
    if not on_view_enabled() or not llm_available():
        return False
    if pending(mid):
        return True
    mem = db.get(int(mid))
    if mem is None or mem.status != "active":
        return False
    if reprocess.nothing_to_fill(mem) or not db.claims_pending(mid):
        return False
    now = time.monotonic()
    with _cond:
        last = _view_attempts.get(int(mid))
        if last is not None and now - last < VIEW_COOLDOWN_SEC:
            return False
        _view_attempts[int(mid)] = now
    enqueue(db, mid, delay=0.0)
    return True


# --- Schedule ---


def run_scheduled(db: Database, *, background: bool = True) -> dict[str, Any] | None:
    """Queue a pending_only reprocess job over all projects; None when one is already active."""
    try:
        job = reprocess.submit(
            db,
            reprocess.ALL_PROJECTS,
            steps(),
            pending_only=True,
            user=None,
            background=background,
            enricher=_enricher,
        )
    except reprocess.JobConflictError as exc:
        logger.info("auto_claims schedule skipped: %s", exc)
        return None
    return job


async def schedule_loop(db: Database) -> None:
    hours = interval_hours()
    if not enabled() or hours <= 0:
        return
    period = hours * 3600.0
    await asyncio.sleep(min(300.0, period))
    while True:
        try:
            await asyncio.to_thread(run_scheduled, db)
        except Exception:
            logger.exception("auto_claims scheduled run failed")
        await asyncio.sleep(period)
