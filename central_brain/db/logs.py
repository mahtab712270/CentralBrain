"""Search-log and LLM-usage repository methods mixed into the Database facade."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from central_brain.db.util import utc_now
from central_brain.models import (
    ValidationError,
    contains_secrets,
    validate_category,
    validate_search_mode,
)


class LogsMixin:
    # --- Search access logs (admin analytics) ---------------------------

    SEARCH_LOG_SOURCES = frozenset({"mcp", "ui", "api"})
    SEARCH_LOG_QUERY_MAX = 500
    SEARCH_LOG_RESULT_IDS_MAX = 20

    def record_search_log(
        self,
        *,
        query: str,
        mode: str,
        project: str = "",
        category: str = "",
        hit_count: int = 0,
        result_ids: list[int] | None = None,
        latency_ms: int = 0,
        user_id: int | None = None,
        source: str = "api",
        error: str | None = None,
    ) -> int:
        """Persist one memory-search access log row. Raises on validation errors."""
        import json

        source = (source or "").strip().lower()
        if source not in self.SEARCH_LOG_SOURCES:
            raise ValidationError(
                f"Invalid search log source '{source}'. "
                f"Allowed: {', '.join(sorted(self.SEARCH_LOG_SOURCES))}"
            )
        mode = validate_search_mode(mode)
        q = (query or "").strip()
        if not q:
            raise ValidationError("search log query must not be empty")
        if contains_secrets(q):
            q = "[redacted]"
        elif len(q) > self.SEARCH_LOG_QUERY_MAX:
            q = q[: self.SEARCH_LOG_QUERY_MAX]
        project = (project or "").strip()
        category = (category or "").strip()
        if category:
            try:
                category = validate_category(category)
            except ValidationError:
                category = category[:64]
        ids = [int(i) for i in (result_ids or []) if int(i) > 0]
        ids = ids[: self.SEARCH_LOG_RESULT_IDS_MAX]
        latency_ms = max(0, int(latency_ms))
        hit_count = max(0, int(hit_count))
        err = (error or "").strip()[:500] or None
        now = utc_now()
        with self.connect() as conn:
            row = conn.execute(
                """
                INSERT INTO memory_search_logs (
                  project, query, mode, category, hit_count, result_ids,
                  latency_ms, user_id, source, error, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    project,
                    q,
                    mode,
                    category,
                    hit_count,
                    json.dumps(ids),
                    latency_ms,
                    int(user_id) if user_id else None,
                    source,
                    err,
                    now,
                ),
            ).fetchone()
            conn.commit()
        return int(row["id"])

    def search_stats(
        self,
        *,
        days: int = 7,
        project: str = "",
    ) -> dict[str, Any]:
        """Aggregate search-log metrics for the admin dashboard."""
        days = max(1, min(int(days), 365))
        project = (project or "").strip()
        since_dt = datetime.now(timezone.utc).replace(microsecond=0)
        since = (since_dt - timedelta(days=days)).isoformat().replace("+00:00", "Z")
        clauses = ["created_at >= %s"]
        params: list[Any] = [since]
        if project:
            clauses.append("project = %s")
            params.append(project)
        where = " AND ".join(clauses)

        with self.connect() as conn:
            totals = conn.execute(
                f"""
                SELECT
                  COUNT(*) AS total,
                  COUNT(*) FILTER (WHERE hit_count = 0) AS zero_hits,
                  COALESCE(AVG(latency_ms), 0) AS avg_latency,
                  COUNT(DISTINCT user_id) FILTER (WHERE user_id IS NOT NULL) AS unique_users
                FROM memory_search_logs
                WHERE {where}
                """,
                params,
            ).fetchone()
            by_day = conn.execute(
                f"""
                SELECT LEFT(created_at, 10) AS day, COUNT(*) AS c
                FROM memory_search_logs
                WHERE {where}
                GROUP BY LEFT(created_at, 10)
                ORDER BY day
                """,
                params,
            ).fetchall()
            by_mode = conn.execute(
                f"""
                SELECT mode, COUNT(*) AS c
                FROM memory_search_logs
                WHERE {where}
                GROUP BY mode
                ORDER BY c DESC
                """,
                params,
            ).fetchall()
            by_project = conn.execute(
                f"""
                SELECT COALESCE(NULLIF(project, ''), '(all)') AS project, COUNT(*) AS c
                FROM memory_search_logs
                WHERE {where}
                GROUP BY COALESCE(NULLIF(project, ''), '(all)')
                ORDER BY c DESC
                LIMIT 15
                """,
                params,
            ).fetchall()
            by_source = conn.execute(
                f"""
                SELECT source, COUNT(*) AS c
                FROM memory_search_logs
                WHERE {where}
                GROUP BY source
                ORDER BY c DESC
                """,
                params,
            ).fetchall()

        total = int(totals["total"] or 0)
        zero = int(totals["zero_hits"] or 0)
        return {
            "days": days,
            "project": project,
            "since": since,
            "total_searches": total,
            "zero_hit_count": zero,
            "zero_hit_rate": (zero / total) if total else None,
            "avg_latency_ms": round(float(totals["avg_latency"] or 0), 1),
            "unique_users": int(totals["unique_users"] or 0),
            "by_day": {r["day"]: int(r["c"]) for r in by_day},
            "by_mode": {r["mode"]: int(r["c"]) for r in by_mode},
            "by_project": {r["project"]: int(r["c"]) for r in by_project},
            "by_source": {r["source"]: int(r["c"]) for r in by_source},
            # top_queries moved to paginated list_top_queries; keep empty for API compat
            "top_queries": [],
        }

    def _search_log_since(self, days: int) -> str:
        days = max(1, min(int(days), 365))
        since_dt = datetime.now(timezone.utc).replace(microsecond=0)
        return (since_dt - timedelta(days=days)).isoformat().replace("+00:00", "Z")

    def count_search_logs(
        self,
        *,
        days: int = 7,
        project: str = "",
        q: str = "",
    ) -> int:
        since = self._search_log_since(days)
        clauses = ["created_at >= %s"]
        params: list[Any] = [since]
        project = (project or "").strip()
        if project:
            clauses.append("project = %s")
            params.append(project)
        q = (q or "").strip()
        if q:
            clauses.append("query ILIKE %s")
            params.append(f"%{q}%")
        sql = f"SELECT COUNT(*) AS c FROM memory_search_logs WHERE {' AND '.join(clauses)}"
        with self.connect() as conn:
            row = conn.execute(sql, params).fetchone()
        return int(row["c"] if row else 0)

    def list_search_logs(
        self,
        *,
        days: int = 7,
        project: str = "",
        limit: int = 100,
        offset: int = 0,
        q: str = "",
        order_by: str = "created_at",
        order_dir: str = "desc",
    ) -> list[dict[str, Any]]:
        """Recent search log rows for the admin dashboard table."""
        import json

        limit = max(1, min(int(limit), 100))
        offset = max(0, int(offset))
        project = (project or "").strip()
        since = self._search_log_since(days)
        clauses = ["l.created_at >= %s"]
        params: list[Any] = [since]
        if project:
            clauses.append("l.project = %s")
            params.append(project)
        q = (q or "").strip()
        if q:
            clauses.append("l.query ILIKE %s")
            params.append(f"%{q}%")
        col_map = {
            "id": "l.id",
            "created_at": "l.created_at",
            "project": "l.project",
            "mode": "l.mode",
            "hit_count": "l.hit_count",
            "latency_ms": "l.latency_ms",
            "source": "l.source",
            "username": "u.username",
            "query": "l.query",
        }
        ob = col_map.get((order_by or "created_at").strip().lower(), "l.created_at")
        od = "ASC" if (order_dir or "").strip().lower() == "asc" else "DESC"
        params.extend([limit, offset])
        sql = f"""
            SELECT l.*, u.username
            FROM memory_search_logs l
            LEFT JOIN users u ON u.id = l.user_id
            WHERE {" AND ".join(clauses)}
            ORDER BY {ob} {od}, l.id DESC
            LIMIT %s OFFSET %s
        """
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            ids = r.get("result_ids") or []
            if isinstance(ids, str):
                try:
                    ids = json.loads(ids)
                except json.JSONDecodeError:
                    ids = []
            out.append(
                {
                    "id": int(r["id"]),
                    "project": r["project"] or "",
                    "query": r["query"],
                    "mode": r["mode"],
                    "category": r["category"] or "",
                    "hit_count": int(r["hit_count"]),
                    "result_ids": list(ids) if ids else [],
                    "latency_ms": int(r["latency_ms"]),
                    "user_id": r.get("user_id"),
                    "username": r.get("username") or "",
                    "source": r["source"],
                    "error": r.get("error"),
                    "created_at": r["created_at"],
                }
            )
        return out

    def count_top_queries(
        self,
        *,
        days: int = 7,
        project: str = "",
        q: str = "",
    ) -> int:
        since = self._search_log_since(days)
        clauses = ["created_at >= %s"]
        params: list[Any] = [since]
        project = (project or "").strip()
        if project:
            clauses.append("project = %s")
            params.append(project)
        q = (q or "").strip()
        if q:
            clauses.append("query ILIKE %s")
            params.append(f"%{q}%")
        sql = f"""
            SELECT COUNT(*) AS c FROM (
              SELECT query FROM memory_search_logs
              WHERE {" AND ".join(clauses)}
              GROUP BY query
            ) t
        """
        with self.connect() as conn:
            row = conn.execute(sql, params).fetchone()
        return int(row["c"] if row else 0)

    def list_top_queries(
        self,
        *,
        days: int = 7,
        project: str = "",
        limit: int = 25,
        offset: int = 0,
        q: str = "",
        order_by: str = "count",
        order_dir: str = "desc",
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 100))
        offset = max(0, int(offset))
        since = self._search_log_since(days)
        clauses = ["created_at >= %s"]
        params: list[Any] = [since]
        project = (project or "").strip()
        if project:
            clauses.append("project = %s")
            params.append(project)
        q = (q or "").strip()
        if q:
            clauses.append("query ILIKE %s")
            params.append(f"%{q}%")
        order_map = {
            "query": "query",
            "count": "c",
            "avg_hits": "avg_hits",
            "last_seen": "last_seen",
        }
        ob = order_map.get((order_by or "count").strip().lower(), "c")
        od = "ASC" if (order_dir or "").strip().lower() == "asc" else "DESC"
        params.extend([limit, offset])
        sql = f"""
            SELECT query, COUNT(*) AS c,
                   AVG(hit_count)::float AS avg_hits,
                   MAX(created_at) AS last_seen
            FROM memory_search_logs
            WHERE {" AND ".join(clauses)}
            GROUP BY query
            ORDER BY {ob} {od}, query ASC
            LIMIT %s OFFSET %s
        """
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            {
                "query": r["query"],
                "count": int(r["c"]),
                "avg_hits": round(float(r["avg_hits"] or 0), 2),
                "last_seen": r["last_seen"],
            }
            for r in rows
        ]

    LLM_USAGE_PURPOSES = frozenset(
        {
            "judge",
            "extract",
            "reason",
            "rewrite",
            "compress",
            "curate",
            "audit",
            "link_suggest",
            "module_plan",
            "conflict",
            "reprocess",
            "other",
        }
    )

    def record_llm_usage(
        self,
        *,
        purpose: str,
        model: str = "",
        project: str = "",
        user_id: int | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        estimated: bool = False,
        latency_ms: int = 0,
        ok: bool = True,
        error: str | None = None,
    ) -> int:
        """Persist one LLM usage row. Raises on invalid purpose."""
        purpose = (purpose or "other").strip().lower()
        if purpose not in self.LLM_USAGE_PURPOSES:
            purpose = "other"
        now = utc_now()
        with self.connect() as conn:
            row = conn.execute(
                """
                INSERT INTO memory_llm_usage_logs (
                  purpose, model, project, user_id,
                  prompt_tokens, completion_tokens, total_tokens,
                  estimated, latency_ms, ok, error, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    purpose,
                    (model or "")[:200],
                    (project or "").strip()[:200],
                    int(user_id) if user_id else None,
                    max(0, int(prompt_tokens)),
                    max(0, int(completion_tokens)),
                    max(0, int(total_tokens)),
                    bool(estimated),
                    max(0, int(latency_ms)),
                    bool(ok),
                    ((error or "").strip()[:500] or None),
                    now,
                ),
            ).fetchone()
            conn.commit()
        return int(row["id"])

    def llm_usage_stats(
        self,
        *,
        days: int = 7,
        project: str = "",
    ) -> dict[str, Any]:
        since = self._search_log_since(days)
        clauses = ["created_at >= %s"]
        params: list[Any] = [since]
        project = (project or "").strip()
        if project:
            clauses.append("project = %s")
            params.append(project)
        where = " AND ".join(clauses)
        with self.connect() as conn:
            totals = conn.execute(
                f"""
                SELECT
                  COUNT(*) AS total_calls,
                  COALESCE(SUM(total_tokens), 0) AS total_tokens,
                  COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                  COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                  COUNT(*) FILTER (WHERE NOT ok) AS failed_calls,
                  COALESCE(AVG(latency_ms), 0) AS avg_latency
                FROM memory_llm_usage_logs
                WHERE {where}
                """,
                params,
            ).fetchone()
            by_purpose = conn.execute(
                f"""
                SELECT purpose, COUNT(*) AS c, COALESCE(SUM(total_tokens), 0) AS tokens
                FROM memory_llm_usage_logs
                WHERE {where}
                GROUP BY purpose
                ORDER BY tokens DESC
                """,
                params,
            ).fetchall()
            by_day = conn.execute(
                f"""
                SELECT LEFT(created_at, 10) AS day,
                       COUNT(*) AS c,
                       COALESCE(SUM(total_tokens), 0) AS tokens
                FROM memory_llm_usage_logs
                WHERE {where}
                GROUP BY LEFT(created_at, 10)
                ORDER BY day
                """,
                params,
            ).fetchall()
        return {
            "days": days,
            "project": project,
            "since": since,
            "total_calls": int(totals["total_calls"] or 0),
            "total_tokens": int(totals["total_tokens"] or 0),
            "prompt_tokens": int(totals["prompt_tokens"] or 0),
            "completion_tokens": int(totals["completion_tokens"] or 0),
            "failed_calls": int(totals["failed_calls"] or 0),
            "avg_latency_ms": round(float(totals["avg_latency"] or 0), 1),
            "by_purpose": {
                r["purpose"]: {"calls": int(r["c"]), "tokens": int(r["tokens"])}
                for r in by_purpose
            },
            "by_day": {
                r["day"]: {"calls": int(r["c"]), "tokens": int(r["tokens"])}
                for r in by_day
            },
        }

    def count_llm_usage_logs(
        self,
        *,
        days: int = 7,
        project: str = "",
        q: str = "",
    ) -> int:
        since = self._search_log_since(days)
        clauses = ["created_at >= %s"]
        params: list[Any] = [since]
        project = (project or "").strip()
        if project:
            clauses.append("project = %s")
            params.append(project)
        q = (q or "").strip()
        if q:
            clauses.append("(purpose ILIKE %s OR model ILIKE %s OR COALESCE(error,'') ILIKE %s)")
            like = f"%{q}%"
            params.extend([like, like, like])
        sql = f"SELECT COUNT(*) AS c FROM memory_llm_usage_logs WHERE {' AND '.join(clauses)}"
        with self.connect() as conn:
            row = conn.execute(sql, params).fetchone()
        return int(row["c"] if row else 0)

    def list_llm_usage_logs(
        self,
        *,
        days: int = 7,
        project: str = "",
        limit: int = 25,
        offset: int = 0,
        q: str = "",
        order_by: str = "created_at",
        order_dir: str = "desc",
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 100))
        offset = max(0, int(offset))
        since = self._search_log_since(days)
        clauses = ["l.created_at >= %s"]
        params: list[Any] = [since]
        project = (project or "").strip()
        if project:
            clauses.append("l.project = %s")
            params.append(project)
        q = (q or "").strip()
        if q:
            clauses.append(
                "(l.purpose ILIKE %s OR l.model ILIKE %s OR COALESCE(l.error,'') ILIKE %s)"
            )
            like = f"%{q}%"
            params.extend([like, like, like])
        col_map = {
            "id": "l.id",
            "created_at": "l.created_at",
            "purpose": "l.purpose",
            "model": "l.model",
            "project": "l.project",
            "total_tokens": "l.total_tokens",
            "prompt_tokens": "l.prompt_tokens",
            "completion_tokens": "l.completion_tokens",
            "latency_ms": "l.latency_ms",
            "username": "u.username",
            "ok": "l.ok",
        }
        ob = col_map.get((order_by or "created_at").strip().lower(), "l.created_at")
        od = "ASC" if (order_dir or "").strip().lower() == "asc" else "DESC"
        params.extend([limit, offset])
        sql = f"""
            SELECT l.*, u.username
            FROM memory_llm_usage_logs l
            LEFT JOIN users u ON u.id = l.user_id
            WHERE {" AND ".join(clauses)}
            ORDER BY {ob} {od}, l.id DESC
            LIMIT %s OFFSET %s
        """
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            {
                "id": int(r["id"]),
                "purpose": r["purpose"],
                "model": r["model"] or "",
                "project": r["project"] or "",
                "user_id": r.get("user_id"),
                "username": r.get("username") or "",
                "prompt_tokens": int(r["prompt_tokens"] or 0),
                "completion_tokens": int(r["completion_tokens"] or 0),
                "total_tokens": int(r["total_tokens"] or 0),
                "estimated": bool(r["estimated"]),
                "latency_ms": int(r["latency_ms"] or 0),
                "ok": bool(r["ok"]),
                "error": r.get("error"),
                "created_at": r["created_at"],
            }
            for r in rows
        ]
