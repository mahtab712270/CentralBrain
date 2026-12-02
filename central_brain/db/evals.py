"""Eval-lab repository methods mixed into the Database facade."""

from __future__ import annotations

import json
from typing import Any

from central_brain.db.util import utc_now
from central_brain.models import User, ValidationError, contains_secrets, validate_project

QUESTION_MAX = 1000
TAG_MAX = 50


def _jsonish(value: Any, default: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return default if value is None else value


def _row_to_question(r: Any) -> dict[str, Any]:
    return {
        "id": int(r["id"]),
        "project": r["project"],
        "question": r["question"],
        "expected_memory_ids": [int(x) for x in _jsonish(r["expected_memory_ids"], [])],
        "expect_unknown": bool(r["expect_unknown"]),
        "tags": list(_jsonish(r["tags"], [])),
        "created_by": r["created_by"],
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
    }


class EvalMixin:
    def save_eval_question(
        self,
        project: str,
        question: str,
        *,
        expected_memory_ids: list[int] | None = None,
        expect_unknown: bool = False,
        tags: list[str] | None = None,
        question_id: int = 0,
        user: User | None = None,
    ) -> dict[str, Any]:
        project = validate_project(project)
        if user is not None:
            self.require_project_access(user, project)
        text = " ".join((question or "").split())
        if not text:
            raise ValidationError("question must not be empty")
        if len(text) > QUESTION_MAX:
            raise ValidationError(f"question must be at most {QUESTION_MAX} characters")
        if contains_secrets(text):
            raise ValidationError("Refusing to store a question that looks like a secret.")
        ids = sorted({int(i) for i in (expected_memory_ids or []) if int(i) > 0})
        if expect_unknown and ids:
            raise ValidationError("expect_unknown questions must not list expected_memory_ids")
        if not expect_unknown and not ids:
            raise ValidationError("give expected_memory_ids, or set expect_unknown=true")
        for mid in ids:
            mem = self.get(mid)
            if mem is None or mem.project != project:
                raise ValidationError(f"Memory {mid} is not in project '{project}'")
        clean_tags = sorted({str(t).strip()[:TAG_MAX] for t in (tags or []) if str(t).strip()})
        now = utc_now()
        with self.connect() as conn:
            if question_id:
                row = conn.execute(
                    "SELECT * FROM eval_questions WHERE id = %s AND project = %s", (question_id, project)
                ).fetchone()
                if row is None:
                    raise KeyError(f"Eval question {question_id} not found in '{project}'")
                conn.execute(
                    """
                    UPDATE eval_questions
                    SET question = %s, expected_memory_ids = %s::jsonb, expect_unknown = %s,
                        tags = %s::jsonb, updated_at = %s
                    WHERE id = %s
                    """,
                    (text, json.dumps(ids), bool(expect_unknown), json.dumps(clean_tags), now, question_id),
                )
                qid = question_id
            else:
                qid = self._insert_returning_id(
                    conn,
                    """
                    INSERT INTO eval_questions (
                      project, question, expected_memory_ids, expect_unknown, tags,
                      created_by, created_at, updated_at
                    ) VALUES (%s, %s, %s::jsonb, %s, %s::jsonb, %s, %s, %s)
                    """,
                    (
                        project, text, json.dumps(ids), bool(expect_unknown), json.dumps(clean_tags),
                        user.id if user else None, now, now,
                    ),
                )
            row = conn.execute("SELECT * FROM eval_questions WHERE id = %s", (qid,)).fetchone()
            conn.commit()
        return _row_to_question(row)

    def list_eval_questions(self, project: str, *, user: User | None = None) -> list[dict[str, Any]]:
        project = validate_project(project)
        if user is not None:
            self.require_project_access(user, project)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM eval_questions WHERE project = %s ORDER BY id", (project,)
            ).fetchall()
        return [_row_to_question(r) for r in rows]

    def delete_eval_question(self, question_id: int, *, user: User | None = None) -> bool:
        with self.connect() as conn:
            row = conn.execute("SELECT project FROM eval_questions WHERE id = %s", (question_id,)).fetchone()
            if row is None:
                raise KeyError(f"Eval question {question_id} not found")
            if user is not None:
                self.require_project_access(user, row["project"])
            conn.execute("DELETE FROM eval_questions WHERE id = %s", (question_id,))
            conn.commit()
        return True

    def list_eval_runs(
        self, project: str, *, user: User | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        project = validate_project(project)
        if user is not None:
            self.require_project_access(user, project)
        limit = max(1, min(int(limit), 200))
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM eval_runs WHERE project = %s ORDER BY id DESC LIMIT %s", (project, limit)
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "project": r["project"],
                "config": _jsonish(r["config"], {}),
                "metrics": _jsonish(r["metrics"], {}),
                "created_by": r["created_by"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def get_eval_run(self, run_id: int, *, user: User | None = None) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM eval_runs WHERE id = %s", (run_id,)).fetchone()
            if row is None:
                raise KeyError(f"Eval run {run_id} not found")
            if user is not None:
                self.require_project_access(user, row["project"])
            res = conn.execute(
                "SELECT * FROM eval_run_results WHERE run_id = %s ORDER BY id", (run_id,)
            ).fetchall()
        return {
            "id": int(row["id"]),
            "project": row["project"],
            "config": _jsonish(row["config"], {}),
            "metrics": _jsonish(row["metrics"], {}),
            "created_at": row["created_at"],
            "results": [
                {
                    "question_id": r["question_id"],
                    "question": r["question"],
                    "expected_ids": _jsonish(r["expected_ids"], []),
                    "returned_ids": _jsonish(r["returned_ids"], []),
                    "metrics": _jsonish(r["metrics"], {}),
                    "latency_ms": r["latency_ms"],
                }
                for r in res
            ],
        }
