"""Job-queue groundwork: enqueue, status, and in-process run.

Job rows live in Postgres (runtime_jobs). Redis is only an optional signal;
if Redis is down, work still runs in-process. This is groundwork for
reprocess, not the full MCP task protocol.
"""

from __future__ import annotations

import json
import threading
from typing import Any, Callable

from central_brain.db.util import utc_now


class JobQueue:
    def __init__(self, db: Any) -> None:
        self.db = db

    def enqueue(self, name: str, payload: dict[str, Any] | None = None) -> int:
        now = utc_now()
        with self.db.connect() as conn:
            job_id = self.db._insert_returning_id(
                conn,
                """
                INSERT INTO runtime_jobs (name, status, payload, result, error, created_at, updated_at)
                VALUES (%s, 'queued', %s::jsonb, '{}'::jsonb, '', %s, %s)
                """,
                (name, json.dumps(payload or {}), now, now),
            )
            conn.commit()
        return int(job_id)

    def status(self, job_id: int) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM runtime_jobs WHERE id = %s", (job_id,)
            ).fetchone()
        if row is None:
            return None
        return dict(row)

    def mark(self, job_id: int, status: str, *, result: dict | None = None, error: str = "") -> None:
        now = utc_now()
        started = now if status == "running" else None
        finished = now if status in {"done", "error"} else None
        with self.db.connect() as conn:
            conn.execute(
                """
                UPDATE runtime_jobs
                   SET status = %s,
                       result = COALESCE(%s::jsonb, result),
                       error = %s,
                       updated_at = %s,
                       started_at = COALESCE(%s, started_at),
                       finished_at = COALESCE(%s, finished_at)
                 WHERE id = %s
                """,
                (
                    status,
                    json.dumps(result) if result is not None else None,
                    error or "",
                    now,
                    started,
                    finished,
                    job_id,
                ),
            )
            conn.commit()

    def run_in_process(self, job_id: int, fn: Callable[[dict[str, Any]], dict[str, Any] | None]) -> None:
        row = self.status(job_id)
        if row is None:
            return
        self.mark(job_id, "running")
        try:
            payload = row.get("payload") or {}
            if isinstance(payload, str):
                payload = json.loads(payload)
            result = fn(payload) or {}
            self.mark(job_id, "done", result=result)
        except Exception as exc:
            self.mark(job_id, "error", error=f"{type(exc).__name__}: {exc}")

    def enqueue_and_run(self, name: str, payload: dict[str, Any], fn: Callable[[dict[str, Any]], dict[str, Any] | None]) -> int:
        job_id = self.enqueue(name, payload)

        def _go() -> None:
            self.run_in_process(job_id, fn)

        threading.Thread(target=_go, name=f"centralbrain-job-{job_id}", daemon=True).start()
        return job_id
