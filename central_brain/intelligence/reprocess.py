"""2.0 Phase 1: reprocess existing memories into the claim model.

Jobs live in ``memory_reprocess_jobs``. One queued/running job per project
(partial unique index); a ``*`` job (all projects) blocks per-project jobs and
vice versa. Steps run in fixed order, each fail-open per memory. The cursor
(step + last memory id) is saved after every batch so an interrupted job can
resume. ``dry_run`` counts what would change and writes nothing.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Protocol

import psycopg

from central_brain.models import (
    EVIDENCE_AUTHORITY,
    SCOPE_MAX,
    STABILITIES,
    ForbiddenError,
    Memory,
    User,
    ValidationError,
    validate_project,
)

if TYPE_CHECKING:
    from central_brain.db.database import Database

logger = logging.getLogger(__name__)

STEPS = ("backfill", "embeddings", "llm_enrich", "conflicts", "quality")
DEFAULT_STEPS = ("backfill", "embeddings", "conflicts")
ALL_PROJECTS = "*"
BATCH_SIZE = 50
PROGRESS_INTERVAL_SEC = 3.0
ACTIVE_STATUSES = ("queued", "running")
FINAL_STATUSES = ("done", "failed", "cancelled")
ERROR_SAMPLES = 5

# LLM guesses may never grant more authority than code_change; higher kinds need a human.
LLM_EVIDENCE_MAX_AUTHORITY = EVIDENCE_AUTHORITY["code_change"]

CATEGORY_STABILITY = {
    "architecture": "stable",
    "database": "stable",
    "business_rule": "stable",
    "convention": "stable",
    "bug": "volatile",
    "workflow": "volatile",
}

# Steps that only look at active memories; the rest cover every row.
_ACTIVE_ONLY_STEPS = frozenset({"llm_enrich", "conflicts", "quality"})


class JobConflictError(ValidationError):
    """Another reprocess job already covers this project."""


def _now() -> str:
    from central_brain.db.database import utc_now

    return utc_now()


def min_confidence() -> float:
    try:
        return float(os.environ.get("MEMORY_REPROCESS_MIN_CONFIDENCE") or 0.7)
    except ValueError:
        return 0.7


def stale_after_sec() -> float:
    try:
        return float(os.environ.get("MEMORY_REPROCESS_STALE_SEC") or 600)
    except ValueError:
        return 600.0


def _jsonish(value: Any, default: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return default if value is None else value


def require_admin(user: User | None) -> None:
    if user is not None and not user.is_super_admin:
        raise ForbiddenError("Reprocess is restricted to super_admin")


def validate_steps(steps: Any) -> list[str]:
    if isinstance(steps, str):
        steps = [s for s in steps.replace(" ", "").split(",") if s]
    if not steps:
        return list(DEFAULT_STEPS)
    chosen = {str(s).strip().lower() for s in steps}
    unknown = chosen - set(STEPS)
    if unknown:
        raise ValidationError(f"Unknown reprocess steps: {sorted(unknown)}; allowed: {list(STEPS)}")
    return [s for s in STEPS if s in chosen]


def _row_to_job(r: Any) -> dict[str, Any]:
    total = int(r["total"] or 0)
    processed = int(r["processed"] or 0)
    return {
        "id": int(r["id"]),
        "project": r["project"],
        "steps": list(_jsonish(r["steps"], [])),
        "dry_run": bool(r["dry_run"]),
        "pending_only": bool(r.get("pending_only")),
        "status": r["status"],
        "total": total,
        "processed": processed,
        "changed": int(r["changed"] or 0),
        "skipped": int(r.get("skipped") or 0),
        "failed": int(r["failed"] or 0),
        "progress": round(processed / total, 4) if total else (1.0 if r["status"] == "done" else 0.0),
        "cursor": dict(_jsonish(r["cursor"], {})),
        "summary": dict(_jsonish(r["summary"], {})),
        "error": r["error"],
        "cancel_requested": bool(r["cancel_requested"]),
        "started_by": r["started_by"],
        "created_at": r["created_at"],
        "started_at": r["started_at"],
        "heartbeat_at": r.get("heartbeat_at"),
        "finished_at": r["finished_at"],
    }


def _is_stale(row: Any) -> bool:
    beat = row.get("heartbeat_at") or row.get("started_at") or row.get("created_at")
    if not beat:
        return True
    try:
        ts = datetime.strptime(beat, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    age = (datetime.now(timezone.utc) - ts).total_seconds()
    return age > stale_after_sec()


_THREADS: dict[int, threading.Thread] = {}
_THREADS_LOCK = threading.Lock()


def _thread_alive(job_id: int) -> bool:
    with _THREADS_LOCK:
        t = _THREADS.get(job_id)
        return bool(t and t.is_alive())


def _expire_stale(conn: psycopg.Connection) -> None:
    """Mark active jobs whose runner died (no live thread, old heartbeat) as failed."""
    rows = conn.execute(
        "SELECT * FROM memory_reprocess_jobs WHERE status IN ('queued','running')"
    ).fetchall()
    for r in rows:
        if _thread_alive(int(r["id"])) or not _is_stale(r):
            continue
        conn.execute(
            """
            UPDATE memory_reprocess_jobs
            SET status = 'failed', finished_at = %s,
                error = 'interrupted (stale heartbeat); resume to continue from cursor'
            WHERE id = %s
            """,
            (_now(), r["id"]),
        )


def create_job(
    db: Database,
    project: str = "",
    steps: Any = None,
    *,
    dry_run: bool = False,
    pending_only: bool = False,
    user: User | None = None,
) -> dict[str, Any]:
    require_admin(user)
    project = (project or "").strip() or ALL_PROJECTS
    if project != ALL_PROJECTS:
        project = validate_project(project)
    chosen = validate_steps(steps)
    with db.connect() as conn:
        if project != ALL_PROJECTS:
            exists = conn.execute(
                "SELECT 1 FROM projects WHERE name = %s "
                "UNION SELECT 1 FROM memories WHERE project = %s LIMIT 1",
                (project, project),
            ).fetchone()
            if exists is None:
                raise ValidationError(f"Unknown project: {project}")
        _expire_stale(conn)
        active = {
            r["project"]
            for r in conn.execute(
                "SELECT project FROM memory_reprocess_jobs WHERE status IN ('queued','running')"
            ).fetchall()
        }
        if project == ALL_PROJECTS and active:
            conn.commit()
            raise JobConflictError(
                f"Reprocess already active for: {sorted(active)}; wait or cancel first"
            )
        if project != ALL_PROJECTS and (ALL_PROJECTS in active or project in active):
            conn.commit()
            raise JobConflictError(
                "A reprocess job is already active for this project (or for all projects)"
            )
        try:
            row = conn.execute(
                """
                INSERT INTO memory_reprocess_jobs (
                  project, steps, dry_run, pending_only, status, started_by, created_at
                ) VALUES (%s, %s::jsonb, %s, %s, 'queued', %s, %s)
                RETURNING *
                """,
                (
                    project, json.dumps(chosen), bool(dry_run), bool(pending_only),
                    user.id if user else None, _now(),
                ),
            ).fetchone()
        except psycopg.errors.UniqueViolation as exc:
            conn.rollback()
            raise JobConflictError("A reprocess job is already active for this project") from exc
        conn.commit()
    return _row_to_job(row)


def get_job(db: Database, job_id: int, *, user: User | None = None) -> dict[str, Any]:
    require_admin(user)
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM memory_reprocess_jobs WHERE id = %s", (int(job_id),)
        ).fetchone()
    if row is None:
        raise KeyError(f"Reprocess job {job_id} not found")
    job = _row_to_job(row)
    job["running_here"] = _thread_alive(job["id"])
    return job


def list_jobs(
    db: Database,
    *,
    project: str = "",
    limit: int = 20,
    user: User | None = None,
) -> list[dict[str, Any]]:
    require_admin(user)
    limit = max(1, min(int(limit or 20), 200))
    where, params = "", []
    if project:
        where = "WHERE project = %s"
        params.append(project.strip())
    with db.connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM memory_reprocess_jobs {where} ORDER BY id DESC LIMIT %s",
            (*params, limit),
        ).fetchall()
    return [_row_to_job(r) for r in rows]


def request_cancel(db: Database, job_id: int, *, user: User | None = None) -> dict[str, Any]:
    require_admin(user)
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM memory_reprocess_jobs WHERE id = %s FOR UPDATE", (int(job_id),)
        ).fetchone()
        if row is None:
            raise KeyError(f"Reprocess job {job_id} not found")
        if row["status"] == "queued":
            conn.execute(
                "UPDATE memory_reprocess_jobs SET status = 'cancelled', cancel_requested = TRUE, "
                "finished_at = %s WHERE id = %s",
                (_now(), row["id"]),
            )
        elif row["status"] == "running":
            conn.execute(
                "UPDATE memory_reprocess_jobs SET cancel_requested = TRUE WHERE id = %s",
                (row["id"],),
            )
        conn.commit()
    return get_job(db, job_id)


def prepare_resume(db: Database, job_id: int, *, user: User | None = None) -> dict[str, Any]:
    """Re-queue a failed / interrupted job so it continues from its cursor."""
    require_admin(user)
    with db.connect() as conn:
        _expire_stale(conn)
        row = conn.execute(
            "SELECT * FROM memory_reprocess_jobs WHERE id = %s", (int(job_id),)
        ).fetchone()
        if row is None:
            raise KeyError(f"Reprocess job {job_id} not found")
        if row["status"] != "failed":
            conn.commit()
            raise ValidationError(f"Only failed/interrupted jobs can resume (status={row['status']})")
        try:
            conn.execute(
                "UPDATE memory_reprocess_jobs SET status = 'queued', error = NULL, "
                "finished_at = NULL, cancel_requested = FALSE WHERE id = %s",
                (row["id"],),
            )
        except psycopg.errors.UniqueViolation as exc:
            conn.rollback()
            raise JobConflictError("Another job is active for this project") from exc
        conn.commit()
    return get_job(db, job_id)


def start_background(db: Database, job_id: int, **kwargs: Any) -> threading.Thread:
    def _target() -> None:
        try:
            run_job(db, job_id, **kwargs)
        except Exception:
            logger.exception("reprocess job %s crashed", job_id)

    t = threading.Thread(target=_target, name=f"reprocess-{job_id}", daemon=True)
    with _THREADS_LOCK:
        _THREADS[job_id] = t
    t.start()
    return t


def submit(
    db: Database,
    project: str = "",
    steps: Any = None,
    *,
    dry_run: bool = False,
    pending_only: bool = False,
    user: User | None = None,
    background: bool = True,
    **kwargs: Any,
) -> dict[str, Any]:
    job = create_job(db, project, steps, dry_run=dry_run, pending_only=pending_only, user=user)
    if background:
        start_background(db, job["id"], **kwargs)
        return job
    return run_job(db, job["id"], **kwargs)


# --- LLM enrich ---


class EnricherProtocol(Protocol):
    def enrich(self, memory: Memory) -> dict[str, Any] | None: ...


ENRICH_SYSTEM = """You classify one coding-project memory into claim metadata.
Reply with ONLY JSON (no markdown):
{"scope": "<short scope or empty>", "stability": "stable|moderate|volatile",
 "evidence_kind": "code_change|conversation|generated_analysis|llm_inference",
 "confidence": 0.0-1.0}
- scope: where the fact applies (e.g. "legacy MVC app", "new services"); "" when global.
- stability: stable = architecture/long-lived rules; volatile = bugs, versions, temporary workarounds.
- evidence_kind: what the text most likely came from.
"""


class LlmEnricher:
    def __init__(self, db: Database | None = None) -> None:
        self.db = db

    @staticmethod
    def available() -> bool:
        from central_brain.intelligence.llm_judge import llm_api_configured

        return llm_api_configured()

    def enrich(self, memory: Memory) -> dict[str, Any] | None:
        from central_brain.intelligence.llm_judge import llm_extract_model, post_chat_completion
        from central_brain.intelligence.untrusted import UNTRUSTED_PROMPT_RULE, memory_block

        result = post_chat_completion(
            messages=[
                {"role": "system", "content": ENRICH_SYSTEM + "\n" + UNTRUSTED_PROMPT_RULE},
                {
                    "role": "user",
                    "content": memory_block(memory.id, memory.content, category=memory.category),
                },
            ],
            model=llm_extract_model(),
            purpose="reprocess",
            project=memory.project,
            db=self.db,
        )
        parsed = result.get("parsed") if isinstance(result, dict) else None
        return parsed if isinstance(parsed, dict) else None


# --- Steps (return "changed" | "unchanged" | "skipped") ---


def _step_backfill(db: Database, mid: int, dry_run: bool, ctx: dict[str, Any]) -> str:
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM memories WHERE id = %s", (mid,)).fetchone()
        if row is None:
            return "skipped"
        changes: dict[str, Any] = {}
        if row["valid_from"] is None:
            changes["valid_from"] = row["created_at"]
        if row["status"] == "superseded" and row["valid_until"] is None:
            changes["valid_until"] = row["updated_at"]
        if (
            row["source"] == "developer_confirmed"
            and row["verification_status"] == "unverified"
            and row["last_verified_at"] is None
        ):
            changes["verification_status"] = "verified"
            changes["last_verified_at"] = row["updated_at"]
        legacy = (
            conn.execute(
                "SELECT 1 FROM memory_versions WHERE memory_id = %s LIMIT 1", (mid,)
            ).fetchone()
            is None
        )
        if legacy:
            default = CATEGORY_STABILITY.get(row["category"])
            if default and row["stability"] == "moderate":
                changes["stability"] = default
        if row["author_user_id"] is None:
            author = conn.execute(
                """
                SELECT user_id FROM memory_decisions
                WHERE resulting_memory_id = %s AND user_id IS NOT NULL
                UNION ALL
                SELECT user_id FROM memory_drafts
                WHERE resulting_memory_id = %s AND user_id IS NOT NULL
                LIMIT 1
                """,
                (mid, mid),
            ).fetchone()
            if author is not None:
                changes["author_user_id"] = int(author["user_id"])
        if not changes:
            return "unchanged"
        if dry_run:
            return "changed"
        sets = ", ".join(f"{k} = %s" for k in changes)
        conn.execute(f"UPDATE memories SET {sets} WHERE id = %s", (*changes.values(), mid))
        db._record_version(
            conn,
            mid,
            "reprocess_backfill",
            reason="reprocess backfill: " + ", ".join(sorted(changes)),
            actor_user_id=ctx.get("actor_id"),
        )
        conn.commit()
    return "changed"


def _step_embeddings(db: Database, mid: int, dry_run: bool, ctx: dict[str, Any]) -> str:
    with db.connect() as conn:
        row = conn.execute(
            """
            SELECT id, content, embedding IS NOT NULL AS has_vec, embedding_status,
                   embedding_model, embedding_version, embedding_content_hash
            FROM memories WHERE id = %s
            """,
            (mid,),
        ).fetchone()
        if row is None:
            return "skipped"
        probe = dict(row)
        probe["embedding"] = True if probe.pop("has_vec") else None
        if not db.embedding_needs_refresh(probe):
            return "unchanged"
        if dry_run:
            return "changed"
        db._apply_embedding(conn, mid, row["content"] or "", force=True)
        st = conn.execute(
            "SELECT embedding_status FROM memories WHERE id = %s", (mid,)
        ).fetchone()
        conn.commit()
    if not st or st["embedding_status"] != "ready":
        raise RuntimeError("embedding provider failed")
    return "changed"


def nothing_to_fill(mem: Memory) -> bool:
    """llm_enrich only fills empty/default fields; True when none are left."""
    filled = bool(mem.scope) and mem.stability != "moderate"
    if mem.source == "developer_confirmed":
        return filled
    return filled and bool(mem.evidence)


def _step_llm_enrich(db: Database, mid: int, dry_run: bool, ctx: dict[str, Any]) -> str:
    mem = db.get(mid)
    if mem is None or mem.status != "active":
        ctx["detail"] = "not active"
        return "skipped"
    if nothing_to_fill(mem):
        ctx["detail"] = "claim fields already filled"
        if not dry_run:
            db.mark_claims_checked(mid)
        return "unchanged"
    if not ctx.get("force", True) and not db.claims_pending(mid):
        ctx["detail"] = "already checked for this content"
        return "unchanged"
    enricher: EnricherProtocol = ctx["enricher"]
    out = enricher.enrich(mem)
    if not isinstance(out, dict):
        ctx["detail"] = "LLM returned no usable answer"
        return "skipped"
    if not dry_run:
        db.mark_claims_checked(mid)
    try:
        conf = float(out.get("confidence") or 0.0)
    except (TypeError, ValueError):
        conf = 0.0
    if conf < min_confidence():
        ctx["detail"] = f"LLM confidence {conf:.2f} below {min_confidence():.2f}"
        return "skipped"
    updates: dict[str, Any] = {}
    scope = str(out.get("scope") or "").strip()[:SCOPE_MAX]
    if scope and not mem.scope:
        updates["scope"] = scope
    stability = str(out.get("stability") or "").strip().lower()
    if stability in STABILITIES and stability != "moderate" and mem.stability == "moderate":
        updates["stability"] = stability
    kind = str(out.get("evidence_kind") or "").strip().lower()
    # LLM-inferred evidence would understate a human-confirmed fact's authority.
    if (
        mem.source != "developer_confirmed"
        and not mem.evidence
        and kind in EVIDENCE_AUTHORITY
        and EVIDENCE_AUTHORITY[kind] <= LLM_EVIDENCE_MAX_AUTHORITY
    ):
        updates["evidence"] = [
            {"kind": kind, "ref": "reprocess:llm_enrich", "excerpt": "", "added_at": _now()}
        ]
    if not updates:
        ctx["detail"] = "LLM suggested nothing new"
        return "unchanged"
    ctx["detail"] = ", ".join(sorted(updates))
    if dry_run:
        return "changed"
    db.update(
        mid,
        change_kind="reprocess_enrich",
        reason=f"reprocess llm_enrich (confidence {conf:.2f}): " + ", ".join(sorted(updates)),
        **updates,
    )
    return "changed"


def _step_conflicts(db: Database, mid: int, dry_run: bool, ctx: dict[str, Any]) -> str:
    from central_brain.intelligence.conflicts import detect

    mem = db.get(mid)
    if mem is None or mem.status != "active":
        return "skipped"
    found = detect(db, mem, dry_run=dry_run)
    return "changed" if found else "unchanged"


def _step_quality(db: Database, mid: int, dry_run: bool, ctx: dict[str, Any]) -> str:
    from central_brain.intelligence.evaluation import MemoryEvaluator

    ev: MemoryEvaluator = ctx.setdefault("evaluator", MemoryEvaluator(db))
    result = ev.evaluate(mid)
    mem = db.get(mid)
    if mem is None:
        return "skipped"
    prev = db.get_learning_profile(mid)
    if prev is not None and prev.quality is not None and abs(prev.quality - result.quality) < 1e-4:
        return "unchanged"
    if dry_run:
        return "changed"
    db.set_profile_quality(
        mid,
        mem.project,
        quality=result.quality,
        freshness=result.freshness,
        evidence=result.evidence_strength,
    )
    return "changed"


STEP_HANDLERS: dict[str, Callable[[Database, int, bool, dict[str, Any]], str]] = {
    "backfill": _step_backfill,
    "embeddings": _step_embeddings,
    "llm_enrich": _step_llm_enrich,
    "conflicts": _step_conflicts,
    "quality": _step_quality,
}


# --- Runner ---


def _step_ids(db: Database, project: str, step: str) -> list[int]:
    clauses, params = [], []
    if project != ALL_PROJECTS:
        clauses.append("project = %s")
        params.append(project)
    if step in _ACTIVE_ONLY_STEPS:
        clauses.append("status = 'active'")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    with db.connect() as conn:
        rows = conn.execute(f"SELECT id FROM memories {where} ORDER BY id", params).fetchall()
    return [int(r["id"]) for r in rows]


def _save_progress(db: Database, job_id: int, fields: dict[str, Any]) -> bool:
    """Persist counters/cursor; returns True when cancel was requested."""
    fields = {**fields, "heartbeat_at": _now()}
    sets, vals = [], []
    for k, v in fields.items():
        if k in ("cursor", "summary"):
            sets.append(f"{k} = %s::jsonb")
            vals.append(json.dumps(v))
        else:
            sets.append(f"{k} = %s")
            vals.append(v)
    with db.connect() as conn:
        row = conn.execute(
            f"UPDATE memory_reprocess_jobs SET {', '.join(sets)} WHERE id = %s "
            "RETURNING cancel_requested",
            (*vals, job_id),
        ).fetchone()
        conn.commit()
    return bool(row and row["cancel_requested"])


def run_job(
    db: Database,
    job_id: int,
    *,
    enricher: EnricherProtocol | None = None,
    actor_id: int | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run (or resume) a job in the calling thread. Returns the final job dict."""
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM memory_reprocess_jobs WHERE id = %s FOR UPDATE", (int(job_id),)
        ).fetchone()
        if row is None:
            raise KeyError(f"Reprocess job {job_id} not found")
        if row["status"] != "queued":
            conn.commit()
            return _row_to_job(row)
        now = _now()
        conn.execute(
            "UPDATE memory_reprocess_jobs SET status = 'running', "
            "started_at = COALESCE(started_at, %s), heartbeat_at = %s WHERE id = %s",
            (now, now, row["id"]),
        )
        conn.commit()
    job = _row_to_job(row)
    project, steps, dry_run = job["project"], job["steps"], job["dry_run"]
    cursor = job["cursor"] or {}
    done_steps: list[str] = list(cursor.get("done_steps") or [])
    summary: dict[str, Any] = job["summary"] or {}
    counters = {k: job[k] for k in ("processed", "changed", "skipped", "failed")}
    ctx: dict[str, Any] = {
        "actor_id": actor_id or job["started_by"],
        "force": not job["pending_only"],
    }

    try:
        ids_by_step = {s: _step_ids(db, project, s) for s in steps}
        total = sum(len(v) for v in ids_by_step.values())
        _save_progress(db, job_id, {"total": total})

        for step in steps:
            if step in done_steps:
                continue
            stats = summary.setdefault(
                step, {"processed": 0, "changed": 0, "skipped": 0, "failed": 0, "errors": []}
            )
            ids = ids_by_step[step]
            if cursor.get("step") == step:
                last = int(cursor.get("last_id") or 0)
                ids = [i for i in ids if i > last]

            if step == "llm_enrich":
                if enricher is None and not LlmEnricher.available():
                    stats["note"] = "skipped: LLM not configured (MEMORY_LLM_API_KEY)"
                    stats["skipped"] += len(ids)
                    stats["processed"] += len(ids)
                    counters["skipped"] += len(ids)
                    counters["processed"] += len(ids)
                    ids = []
                ctx["enricher"] = enricher or LlmEnricher(db)

            handler = STEP_HANDLERS[step]
            last_save = time.monotonic()
            for n, mid in enumerate(ids, start=1):
                try:
                    outcome = handler(db, mid, dry_run, ctx)
                except Exception as exc:
                    outcome = "failed"
                    logger.warning("reprocess %s #%s failed: %s", step, mid, type(exc).__name__)
                    if len(stats["errors"]) < ERROR_SAMPLES:
                        stats["errors"].append(
                            {"memory_id": mid, "error": f"{type(exc).__name__}: {exc}"[:300]}
                        )
                stats["processed"] += 1
                counters["processed"] += 1
                if outcome in ("changed", "skipped", "failed"):
                    stats[outcome] += 1
                    counters[outcome] += 1
                if (
                    n % BATCH_SIZE
                    and n != len(ids)
                    and time.monotonic() - last_save < PROGRESS_INTERVAL_SEC
                ):
                    continue
                last_save = time.monotonic()
                cursor = {"step": step, "last_id": mid, "done_steps": done_steps}
                cancel = _save_progress(
                    db, job_id, {**counters, "cursor": cursor, "summary": summary}
                )
                if on_progress:
                    on_progress({**counters, "total": total, "step": step})
                if cancel:
                    return _finish(db, job_id, "cancelled", counters, cursor, summary)
            done_steps.append(step)
            cursor = {"step": None, "last_id": 0, "done_steps": done_steps}
            if _save_progress(db, job_id, {**counters, "cursor": cursor, "summary": summary}):
                return _finish(db, job_id, "cancelled", counters, cursor, summary)
        return _finish(db, job_id, "done", counters, cursor, summary)
    except Exception as exc:
        logger.exception("reprocess job %s failed", job_id)
        return _finish(
            db, job_id, "failed", counters, cursor, summary, error=f"{type(exc).__name__}: {exc}"[:500]
        )


def _finish(
    db: Database,
    job_id: int,
    status: str,
    counters: dict[str, int],
    cursor: dict[str, Any],
    summary: dict[str, Any],
    *,
    error: str | None = None,
) -> dict[str, Any]:
    _save_progress(
        db,
        job_id,
        {
            **counters,
            "cursor": cursor,
            "summary": summary,
            "status": status,
            "error": error,
            "finished_at": _now(),
        },
    )
    return get_job(db, job_id)
