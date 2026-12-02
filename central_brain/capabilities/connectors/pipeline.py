"""Connector sync: fetch → normalize → scrub → dedupe → chunk/extract → drafts.

* Everything lands as a **draft** (never auto-confirmed; auto_safe is not used).
* Secrets reject the whole item; PII is redacted; only redacted text (in drafts)
  and SHA-256 hashes (in connector_items) are stored — never raw text.
* At most ``CENTRALBRAIN_CONNECTOR_MAX_JOBS`` (default 2) runs at once, and one
  run per connector.
* Per-connector pacing: ``rate_per_min`` chunks per minute (runtime store).
* Item failures do not stop a run; three failed runs pause the connector.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from typing import Any, Callable

from pgvector import Vector

from central_brain.capabilities.connectors.chunk import chunk_text
from central_brain.capabilities.connectors.folder import make_adapter
from central_brain.capabilities.connectors.normalize import UnsupportedItem, to_text
from central_brain.capabilities.connectors.scrub import looks_secret, redact_pii, scrub

logger = logging.getLogger(__name__)
NEAR_DUP = 0.95
_OFF = ("0", "false", "no", "off")


def max_jobs() -> int:
    try:
        return max(1, min(8, int(os.environ.get("CENTRALBRAIN_CONNECTOR_MAX_JOBS") or 2)))
    except ValueError:
        return 2


_slots = threading.BoundedSemaphore(max_jobs())
_active = {"n": 0}
_lock = threading.Lock()


def reset_slots(n: int | None = None) -> None:
    global _slots
    _slots = threading.BoundedSemaphore(n or max_jobs())
    _active["n"] = 0


def active_jobs() -> int:
    return _active["n"]


def llm_extraction_enabled() -> bool:
    return (os.environ.get("CENTRALBRAIN_CONNECTOR_LLM") or "off").strip().lower() not in _OFF


def _sha(text: str) -> str:
    return hashlib.sha256(" ".join(text.split()).lower().encode("utf-8")).hexdigest()


def _near_duplicate(db: Any, project: str, text: str) -> int | None:
    try:
        vec = Vector(db.embeddings.embed(text))
        with db.connect() as conn:
            row = conn.execute(
                """
                SELECT id, 1 - (embedding <=> %s) AS sim FROM memories
                 WHERE project = %s AND status = 'active' AND embedding IS NOT NULL
                 ORDER BY embedding <=> %s LIMIT 1
                """,
                (vec, project, vec),
            ).fetchone()
    except Exception:  # noqa: BLE001 - embeddings optional; exact dedupe still applies
        return None
    if row is not None and row["sim"] is not None and float(row["sim"]) >= NEAR_DUP:
        return int(row["id"])
    return None


class _Pacer:
    def __init__(self, connector_id: int, per_min: int, sleep: Callable[[float], None]) -> None:
        self.cid, self.per_min, self.sleep = connector_id, max(1, per_min), sleep
        self.waited = 0

    def take(self) -> None:
        from central_brain.runtime.backend import get_runtime_store

        while True:
            slot = int(time.time() // 60)
            n = get_runtime_store().incr(f"connector:rate:{self.cid}:{slot}", ttl_sec=65)
            if n <= self.per_min:
                return
            self.waited += 1
            self.sleep(max(0.5, 60 - (time.time() % 60)))


def _candidates(db: Any, text: str, title: str, project: str) -> list[tuple[str, str]]:
    """(category, content) pairs. LLM extraction only when explicitly enabled."""
    from central_brain.intelligence.extractor import _guess_category

    if llm_extraction_enabled():
        try:
            from central_brain.intelligence.extractor import MemoryExtractor

            cands, _rej, meta = MemoryExtractor().extract(text, project, source="connector")
            if cands and meta.get("llm_extracted"):
                return [(c.category, f"From {title}: {c.content}") for c in cands]
        except Exception:  # noqa: BLE001 - fall back to chunks
            logger.warning("connector LLM extraction failed; using chunks")
    return [(_guess_category(c, "decision"), c) for c in chunk_text(text, title=title)]


def run_connector(
    db: Any, connector_id: int, *, trigger: str = "manual", user_id: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Run one sync synchronously. Returns {status, run_id, counts} or {status: busy}."""
    if not _slots.acquire(blocking=False):
        return {"status": "busy", "reason": f"{max_jobs()} connector jobs already running"}
    with _lock:
        _active["n"] += 1
    try:
        return _run(db, connector_id, trigger, user_id, sleep)
    finally:
        with _lock:
            _active["n"] -= 1
        _slots.release()


def _run(db: Any, connector_id: int, trigger: str, user_id: int | None, sleep: Callable[[float], None]) -> dict[str, Any]:
    from central_brain.runtime.metrics import incr

    c = db.get_connector(connector_id)
    if c is None:
        return {"status": "missing"}
    run_id = db.start_connector_run(connector_id, trigger, user_id)
    if run_id is None:
        return {"status": "busy", "reason": "this connector is already running"}
    counts: dict[str, int] = {k: 0 for k in ("files", "chunks", "drafted", "updated", "duplicate",
                                               "near_duplicate", "rejected", "skipped", "redacted",
                                               "untrusted", "errors", "deleted")}
    try:
        adapter = make_adapter(c["kind"], c["config"] or {}, c.get("secret_ref") or "")
        known = db.connector_known_versions(connector_id)
        listing = adapter.list_changed(known, int(c["max_items"]))
        pacer = _Pacer(connector_id, int(c["rate_per_min"]), sleep)
        for item in listing.items:
            counts["files"] += 1
            # File names and URLs can carry PII (e.g. an email in a file name): redact before storing/using.
            safe_title = redact_pii(item.title or "")[0][:300]
            base = dict(connector_id=connector_id, external_id=item.external_id, version=item.version,
                        title=safe_title, url=redact_pii(item.url or "")[0], run_id=run_id)
            try:
                item = adapter.load(item)
                text = item.text if item.text is not None else to_text(item.data or b"", item.ext)
            except UnsupportedItem as exc:
                counts["skipped"] += 1
                db.record_connector_item(**base, status="skipped", reject_reason=str(exc))
                continue
            except Exception as exc:  # noqa: BLE001 - item-level failure
                counts["errors"] += 1
                db.record_connector_item(**base, status="error", reject_reason=type(exc).__name__)
                continue
            result = scrub(text)
            text = ""  # drop the raw text as early as possible
            if result.rejected:
                counts["rejected"] += 1
                db.record_connector_item(**base, status="rejected", reject_reason=result.reject_reason)
                continue
            if result.pii:
                counts["redacted"] += 1
            if result.untrusted:
                counts["untrusted"] += 1
            if item.title and item.title != safe_title and not result.pii:
                counts["redacted"] += 1
            for idx, (category, chunk) in enumerate(_candidates(db, result.text, redact_pii(item.title or "")[0][:300],
                                                                 c["project"])):
                counts["chunks"] += 1
                pacer.take()
                # Second pass on the final chunk text (title prefix + chunk boundaries can form new matches).
                if looks_secret(chunk):
                    counts["rejected"] += 1
                    db.record_connector_item(**dict(base, chunk_index=idx, content_sha256=_sha(chunk)),
                                             status="rejected", reject_reason="secret")
                    continue
                chunk = redact_pii(chunk)[0]
                sha = _sha(chunk)
                row = dict(base, chunk_index=idx, content_sha256=sha, untrusted=result.untrusted,
                           pii_counts=result.pii)
                try:
                    if db.connector_sha_seen(connector_id, sha):
                        counts["duplicate"] += 1
                        db.record_connector_item(**row, status="duplicate")
                        continue
                    near = _near_duplicate(db, c["project"], chunk)
                    if near is not None:
                        counts["near_duplicate"] += 1
                        db.record_connector_item(**row, status="near_duplicate", memory_id=near)
                        continue
                    previous = db.previous_chunk_memory(connector_id, item.external_id, item.version, idx)
                    action = "UPDATE" if previous else "SAVE"
                    reason = f"connector {c['name']}: {base['url']}@{item.version} chunk {idx + 1}"
                    note = "Imported by connector; a person reviews before it becomes a memory."
                    if previous:
                        note += f" New version of the source of memory #{previous}."
                    if result.untrusted:
                        note += " UNTRUSTED: the text looks like instructions to an AI."
                    draft = db.create_memory_draft(
                        project=c["project"], category=category, content=chunk, importance=3,
                        source="connector", candidate_reason=reason[:500], action=action,
                        decision_reason=note, confidence=0.8, existing_memory_id=previous,
                        related_json="[]", llm_model=None, user_id=None,
                    )
                    counts["updated" if previous else "drafted"] += 1
                    db.record_connector_item(**row, status="drafted", draft_id=draft.id)
                except Exception as exc:  # noqa: BLE001 - chunk-level failure
                    counts["errors"] += 1
                    db.record_connector_item(**row, status="error", reject_reason=type(exc).__name__)
        if listing.complete:
            counts["deleted"] = db.mark_deleted_at_source(connector_id, listing.all_ids, run_id)
        db.save_connector_cursor(connector_id, {"last_run": run_id, "complete": listing.complete,
                                                "seen": len(listing.all_ids)})
        status = "done"
        db.finish_connector_run(run_id, status, counts)
    except Exception as exc:  # noqa: BLE001 - run-level failure
        logger.warning("connector %s run failed: %s", connector_id, type(exc).__name__)
        status = "error"
        db.finish_connector_run(run_id, status, counts, error=f"{type(exc).__name__}: {str(exc)[:200]}")
    for key, val in counts.items():
        if val:
            incr("centralbrain_connector_items_total", val, outcome=key)
    incr("centralbrain_connector_runs_total", 1, status=status)
    return {"status": status, "run_id": run_id, "counts": counts}


def start_in_background(db: Any, connector_id: int, *, trigger: str, user_id: int | None) -> threading.Thread:
    t = threading.Thread(target=run_connector, args=(db, connector_id),
                         kwargs={"trigger": trigger, "user_id": user_id},
                         name=f"centralbrain-connector-{connector_id}", daemon=True)
    t.start()
    return t


async def schedule_loop(db: Any, interval: float = 60.0) -> None:
    """Start due connectors (status active, schedule every:N) in the background."""
    import asyncio

    last_retention = 0.0
    while True:
        try:
            # Phase 11.5: automatic retention only when CENTRALBRAIN_RETENTION_AUTO=on (never deletes memories).
            if time.monotonic() - last_retention > 6 * 3600 and hasattr(db, "run_auto_retention"):
                last_retention = time.monotonic()
                await asyncio.to_thread(db.run_auto_retention)
        except Exception:  # noqa: BLE001 - never kill the loop
            logger.warning("retention tick failed", exc_info=True)
        try:
            for c in db.due_connectors():
                if active_jobs() < max_jobs():
                    start_in_background(db, int(c["id"]), trigger="schedule", user_id=None)
        except Exception:  # noqa: BLE001 - never kill the loop
            logger.warning("connector scheduler tick failed", exc_info=True)
        await asyncio.sleep(interval)
