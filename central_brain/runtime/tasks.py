"""Long jobs as task handles (Phase 13.4).

The MCP specification has no stable task primitive today (the 2025-11-25 experimental Tasks were removed and are
returning as an extension), so long work returns a **task handle** instead of blocking the request:

- ``task_start(kind, project, params)`` -> ``{"task_id", "status": "queued"}``
- ``task_get`` / ``task_list`` / ``task_cancel``

Task rows live in Postgres (``runtime_jobs``, name ``task:<kind>``): any app worker can answer ``task_get``, and
nothing is kept per MCP session (stateless HTTP stays stateless). Work runs on a small bounded thread pool in the
app process; on startup, tasks left ``queued``/``running`` by a restart are marked ``interrupted``.

Permissions: starting a task needs the same permission as the tool it replaces, on that space. Only the creator,
a space admin, or a super admin can read or cancel a task. Results are summaries (counts, ids), never secrets.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable

from central_brain.db.util import utc_now
from central_brain.models import ForbiddenError, ValidationError

if TYPE_CHECKING:
    from central_brain.db.database import Database
    from central_brain.models import User

logger = logging.getLogger(__name__)
PREFIX = "task:"
ACTIVE = ("queued", "running")
FINAL = ("succeeded", "failed", "cancelled", "interrupted")


class Cancelled(Exception):
    pass


@dataclass
class TaskContext:
    db: Database
    task_id: int
    user: User
    project: str
    params: dict[str, Any]

    def progress(self, done: int, total: int, note: str = "") -> None:
        _update(self.db, self.task_id, progress={"done": done, "total": total, "note": note[:200]})

    def check_cancel(self) -> None:
        row = _row(self.db, self.task_id)
        if row and (row["payload"] or {}).get("cancel_requested"):
            raise Cancelled()


@dataclass
class Kind:
    name: str
    permission: str  # rbac.Permission value
    run: Callable[[TaskContext], dict[str, Any]]
    description: str


KINDS: dict[str, Kind] = {}
_pool: ThreadPoolExecutor | None = None
_pool_lock = threading.Lock()


def register(kind: Kind) -> None:
    KINDS[kind.name] = kind


def _executor() -> ThreadPoolExecutor:
    global _pool
    with _pool_lock:
        if _pool is None:
            try:
                n = max(1, min(int(os.environ.get("CENTRALBRAIN_TASK_WORKERS") or 2), 8))
            except ValueError:
                n = 2
            _pool = ThreadPoolExecutor(max_workers=n, thread_name_prefix="cb-task")
        return _pool


def _row(db: Database, task_id: int) -> dict[str, Any] | None:
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM runtime_jobs WHERE id = %s AND name LIKE 'task:%%'", (task_id,)).fetchone()
    if r is None:
        return None
    d = dict(r)
    for k in ("payload", "result"):
        if isinstance(d.get(k), str):
            d[k] = json.loads(d[k])
    return d


def _update(db: Database, task_id: int, *, status: str | None = None, result: dict[str, Any] | None = None,
            error: str | None = None, progress: dict[str, Any] | None = None,
            payload_patch: dict[str, Any] | None = None) -> None:
    now = utc_now()
    sets, params = ["updated_at = %s"], [now]
    if status:
        sets.append("status = %s")
        params.append(status)
        if status == "running":
            sets.append("started_at = %s")
            params.append(now)
        if status in FINAL:
            sets.append("finished_at = %s")
            params.append(now)
    if result is not None:
        sets.append("result = result || %s::jsonb")
        params.append(json.dumps(result, default=str))
    if progress is not None:
        sets.append("result = result || %s::jsonb")
        params.append(json.dumps({"progress": progress}))
    if error is not None:
        sets.append("error = %s")
        params.append(error[:500])
    if payload_patch:
        sets.append("payload = payload || %s::jsonb")
        params.append(json.dumps(payload_patch))
    params.append(task_id)
    with db.connect() as conn:
        conn.execute(f"UPDATE runtime_jobs SET {', '.join(sets)} WHERE id = %s", params)
        conn.commit()


def _public(row: dict[str, Any]) -> dict[str, Any]:
    p = row.get("payload") or {}
    res = dict(row.get("result") or {})
    progress = res.pop("progress", None)
    return {"task_id": int(row["id"]), "kind": row["name"][len(PREFIX):], "project": p.get("project", ""),
            "status": row["status"], "progress": progress, "result": res or None, "error": row.get("error") or "",
            "created_at": str(row.get("created_at") or ""), "started_at": str(row.get("started_at") or ""),
            "finished_at": str(row.get("finished_at") or ""), "cancel_requested": bool(p.get("cancel_requested"))}


def _can_see(db: Database, user: User, row: dict[str, Any]) -> bool:
    p = row.get("payload") or {}
    if user.is_super_admin or int(p.get("created_by") or 0) == int(user.id):
        return True
    try:
        db.require_project_access(user, p.get("project", ""), "admin")
        return True
    except (ForbiddenError, KeyError, ValidationError):
        return False


def start(db: Database, kind: str, *, user: User, project: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    from central_brain import rbac

    k = KINDS.get((kind or "").strip())
    if k is None:
        raise ValidationError(f"unknown task kind '{kind}'. Kinds: {', '.join(sorted(KINDS))}")
    project = (project or "").strip()
    if not project:
        raise ValidationError("project is required")
    perm = rbac.Permission(k.permission)
    rbac.check_service_surface(user, perm)
    db.require_project_access(user, project, rbac.PROJECT_SCOPE.get(perm, "read"))
    params = dict(params or {})
    if len(json.dumps(params, default=str)) > 4000:
        raise ValidationError("params too large")
    now = utc_now()
    with db.connect() as conn:
        task_id = int(db._insert_returning_id(
            conn,
            "INSERT INTO runtime_jobs (name, status, payload, result, error, created_at, updated_at) "
            "VALUES (%s, 'queued', %s::jsonb, '{}'::jsonb, '', %s, %s)",
            (PREFIX + k.name, json.dumps({"project": project, "created_by": int(user.id), "params": params}), now, now),
        ))
        conn.commit()
    try:
        db.write_audit(action="task.start", user=user, project=project, target_type="task", target_id=str(task_id),
                       detail={"kind": k.name})
    except Exception:  # noqa: BLE001
        pass
    ctx = TaskContext(db=db, task_id=task_id, user=user, project=project, params=params)
    _executor().submit(_run, k, ctx, perm)
    return {"task_id": task_id, "kind": k.name, "project": project, "status": "queued",
            "poll": f"task_get(task_id={task_id})"}


def _run(k: Kind, ctx: TaskContext, perm: Any) -> None:
    from central_brain import rbac

    try:
        ctx.check_cancel()
        _update(ctx.db, ctx.task_id, status="running")
        with rbac.scope_for(perm):
            result = k.run(ctx) or {}
        _update(ctx.db, ctx.task_id, status="succeeded", result=result)
    except Cancelled:
        _update(ctx.db, ctx.task_id, status="cancelled")
    except Exception as exc:  # noqa: BLE001 - a task failure is recorded, never raised into the pool
        logger.warning("task %s (%s) failed: %s", ctx.task_id, k.name, type(exc).__name__)
        _update(ctx.db, ctx.task_id, status="failed", error=f"{type(exc).__name__}: {exc}")


def get(db: Database, task_id: int, *, user: User) -> dict[str, Any]:
    row = _row(db, int(task_id))
    if row is None or not _can_see(db, user, row):
        raise KeyError(f"task {task_id} not found")
    return _public(row)


def list_tasks(db: Database, *, user: User, project: str = "", status: str = "", limit: int = 20) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 100))
    where, params = ["name LIKE 'task:%%'"], []
    if project:
        where.append("payload->>'project' = %s")
        params.append(project)
    if status:
        where.append("status = %s")
        params.append(status)
    with db.connect() as conn:
        rows = conn.execute(f"SELECT * FROM runtime_jobs WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT %s",
                            params + [limit * 5]).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        for k in ("payload", "result"):
            if isinstance(d.get(k), str):
                d[k] = json.loads(d[k])
        if _can_see(db, user, d):
            out.append(_public(d))
        if len(out) >= limit:
            break
    return out


def cancel(db: Database, task_id: int, *, user: User) -> dict[str, Any]:
    row = _row(db, int(task_id))
    if row is None or not _can_see(db, user, row):
        raise KeyError(f"task {task_id} not found")
    if row["status"] in ACTIVE:
        _update(db, int(task_id), payload_patch={"cancel_requested": True})
        if row["status"] == "queued":
            _update(db, int(task_id), status="cancelled")
    return get(db, task_id, user=user)


def mark_interrupted(db: Database) -> int:
    """Startup: tasks a restart cut off can never finish; say so instead of showing them as running."""
    try:
        with db.connect() as conn:
            n = conn.execute(
                "UPDATE runtime_jobs SET status = 'interrupted', finished_at = %s, updated_at = %s, "
                "error = 'app restarted while the task was active' "
                "WHERE name LIKE 'task:%%' AND status IN ('queued', 'running')",
                (utc_now(), utc_now()),
            ).rowcount
            conn.commit()
        return int(n or 0)
    except Exception:  # noqa: BLE001
        return 0


# ---- built-in kinds ---------------------------------------------------------------------------------------------

def _eval_run(ctx: TaskContext) -> dict[str, Any]:
    from central_brain.intelligence.eval_lab import run_eval
    from central_brain.intelligence.ranking import ranker_name

    out = run_eval(ctx.db, ctx.project, ranker=ranker_name(str(ctx.params.get("ranker") or "") or None),
                   user=ctx.user, persist=True, trigger="task")
    m = out["metrics"]
    return {"run_id": out["run_id"], "metrics": {k: m.get(k) for k in (
        "questions", "recall@5", "mrr", "idk_accuracy", "citation_coverage", "claim_support", "latency_ms_p95")}}


def _prune_scan(ctx: TaskContext) -> dict[str, Any]:
    from central_brain.intelligence.pruner import prune_project

    out = prune_project(ctx.db, ctx.project, user=ctx.user, limit=int(ctx.params.get("limit") or 50), dry_run=True)
    cands = out.get("candidates") or []
    return {"dry_run": True, "candidates": len(cands),
            "memory_ids": [c.get("id") or c.get("memory_id") for c in cands][:50]}


def _ai_audit(ctx: TaskContext) -> dict[str, Any]:
    from central_brain.intelligence.curator import audit_project_memories

    out = audit_project_memories(ctx.db, ctx.project, user=ctx.user, limit=int(ctx.params.get("limit") or 30),
                                 persist_drafts=bool(ctx.params.get("persist_drafts", True)))
    return {k: v for k, v in out.items() if isinstance(v, (int, float, str, bool)) or k in ("draft_ids",)}


def _pii_report(ctx: TaskContext) -> dict[str, Any]:
    out = ctx.db.pii_report(ctx.project, actor=ctx.user)

    def count(v: Any) -> Any:
        if isinstance(v, dict):
            return {k: count(x) for k, x in v.items()}
        if isinstance(v, list):
            return len(v)
        return v

    return {"summary": count({k: v for k, v in out.items() if k != "project"})}


def _learning_replay(ctx: TaskContext) -> dict[str, Any]:
    from central_brain.intelligence.learning_replay import replay

    out = replay(ctx.db, int(ctx.params.get("proposal_id") or 0), user=ctx.user)
    return {k: out.get(k) for k in ("ok", "problems", "delta", "affected_count", "regression_risk", "simulated")}


register(Kind("eval_run", "eval.run", _eval_run, "Run the golden-question eval for a space (stores an eval run)."))
register(Kind("prune_scan", "memory.delete", _prune_scan, "List archive candidates (dry run, changes nothing)."))
register(Kind("ai_audit", "conflict.resolve", _ai_audit, "LLM audit of stale/conflicting memories (drafts only)."))
register(Kind("pii_report", "conflict.resolve", _pii_report, "Personal-data / secret scan of a space (counts only)."))
register(Kind("learning_replay", "learning.approve", _learning_replay,
              "Eval replay of a learning proposal (params: proposal_id); attaches the result, activates nothing."))
