"""Search repository methods mixed into the Database facade."""

from __future__ import annotations

import logging
import os
from typing import Any

from pgvector import Vector

from central_brain.db.util import utc_now
from central_brain.models import (
    Memory,
    User,
    ValidationError,
    sanitize_fts_query,
    validate_category,
    validate_search_mode,
    validate_timestamp,
)

logger = logging.getLogger(__name__)


def ranker_name_early(override: str | None) -> str:
    from central_brain.intelligence.ranking import ranker_name

    return ranker_name(override)


class SearchMixin:
    @staticmethod
    def _validity_clauses(as_of: str | None) -> tuple[list[str], list[Any]]:
        """Only claims valid at `as_of` (default now); as_of also admits superseded rows."""
        at = as_of or utc_now()
        status = "m.status IN ('active','superseded')" if as_of else "m.status = 'active'"
        return (
            [
                status,
                "(m.valid_from IS NULL OR m.valid_from <= %s)",
                "(m.valid_until IS NULL OR m.valid_until > %s)",
            ],
            [at, at],
        )

    def _search_acl_clauses(
        self,
        user: User | None,
        project: str,
        category: str,
        as_of: str | None = None,
    ) -> tuple[list[str], list[Any]]:
        clauses, params = self._validity_clauses(as_of)

        project = project.strip()
        if project:
            if user is not None:
                self.require_project_access(user, project)
            clauses.append("m.project = %s")
            params.append(project)
        elif user is not None and not user.is_super_admin:
            allowed = self.accessible_project_names(user)
            if not allowed:
                return ["FALSE"], []
            placeholders = ",".join(["%s"] * len(allowed))
            clauses.append(f"m.project IN ({placeholders})")
            params.extend(allowed)

        category = category.strip()
        if category:
            category = validate_category(category)
            clauses.append("m.category = %s")
            params.append(category)
        return clauses, params

    def search(
        self,
        query: str,
        project: str = "",
        category: str = "",
        limit: int = 10,
        user: User | None = None,
        mode: str = "hybrid",
        *,
        as_of: str | None = None,
        ranker: str | None = None,
    ) -> list[Memory]:
        from central_brain.intelligence.conflicts import resolve_for_retrieval
        from central_brain.intelligence.ranking import annotate_single_list

        mode = validate_search_mode(mode)
        limit = max(1, min(int(limit), 100))
        query = (query or "").strip()
        if not query:
            return []
        as_of_v = validate_timestamp(as_of, "as_of")

        if mode == "keyword":
            hits = annotate_single_list(
                self._search_keyword(query, project, category, limit, user, as_of=as_of_v),
                "keyword",
            )
        elif mode == "semantic":
            sims: dict[int, float] = {}
            hits = annotate_single_list(
                self._search_semantic(
                    query, project, category, limit, user, as_of=as_of_v, sims_out=sims
                ),
                "semantic",
                sem_sims=sims,
            )
        else:
            hits = self._search_hybrid(
                query, project, category, limit, user, as_of=as_of_v, ranker=ranker
            )
        return hits if as_of_v else resolve_for_retrieval(self, hits)

    def _search_keyword(
        self,
        query: str,
        project: str,
        category: str,
        limit: int,
        user: User | None,
        *,
        as_of: str | None = None,
    ) -> list[Memory]:
        fts_query = sanitize_fts_query(query)
        if not fts_query:
            return []

        clauses, params = self._search_acl_clauses(user, project, category, as_of)
        if clauses == ["FALSE"]:
            return []
        clauses.append("m.search_vector @@ plainto_tsquery('english', %s)")
        params.append(fts_query)
        where = " AND ".join(clauses)
        params.extend([fts_query, limit])

        sql = f"""
            SELECT m.*
            FROM memories m
            WHERE {where}
            ORDER BY m.importance DESC,
                     ts_rank(m.search_vector, plainto_tsquery('english', %s)) DESC,
                     m.updated_at DESC
            LIMIT %s
        """
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_memory(r) for r in rows]

    def _search_semantic(
        self,
        query: str,
        project: str,
        category: str,
        limit: int,
        user: User | None,
        *,
        as_of: str | None = None,
        sims_out: dict[int, float] | None = None,
    ) -> list[Memory]:
        clauses, params = self._search_acl_clauses(user, project, category, as_of)
        if clauses == ["FALSE"]:
            return []
        clauses.append("m.embedding IS NOT NULL")
        clauses.append("m.embedding_status = 'ready'")
        where = " AND ".join(clauses)

        try:
            qvec = self.embeddings.embed(query)
        except Exception as exc:
            raise ValidationError(
                f"Semantic search unavailable: embedding failed ({exc})"
            ) from exc

        qv = Vector(qvec)
        params_full = [qv] + list(params) + [qv, limit]
        sql = f"""
            SELECT m.*, (m.embedding <=> %s) AS sem_dist
            FROM memories m
            WHERE {where}
            ORDER BY m.embedding <=> %s
            LIMIT %s
        """
        with self.connect() as conn:
            rows = conn.execute(sql, params_full).fetchall()
        if sims_out is not None:
            for r in rows:
                if r.get("sem_dist") is not None:
                    sims_out[int(r["id"])] = max(0.0, 1.0 - float(r["sem_dist"]))
        return [self._row_to_memory(r) for r in rows]

    def unknown_query_terms(
        self,
        query: str,
        project: str = "",
        category: str = "",
        user: User | None = None,
        *,
        as_of: str | None = None,
        max_terms: int = 32,
    ) -> list[str]:
        """Stemmed query terms that occur in no memory the caller can see (2.2.0 honesty)."""
        text = (query or "").strip()
        if not text:
            return []
        clauses, params = self._search_acl_clauses(user, project, category, as_of)
        if clauses == ["FALSE"]:
            return []
        where = " AND ".join(clauses)
        sql = f"""
            SELECT l.lex AS lex,
                   EXISTS (
                     SELECT 1 FROM memories m
                     WHERE {where} AND m.search_vector @@ quote_literal(l.lex)::tsquery
                   ) AS found
            FROM unnest(tsvector_to_array(to_tsvector('english', %s))) AS l(lex)
            LIMIT %s
        """
        with self.connect() as conn:
            rows = conn.execute(sql, list(params) + [text[:2000], max_terms]).fetchall()
        return sorted(str(r["lex"]) for r in rows if not r["found"])

    def query_lexeme_tokens(self, query: str, *, max_tokens: int = 64) -> list[tuple[str, str]]:
        """(original token, lexeme) pairs in query order, via Postgres ts_debug ('english')."""
        text = (query or "").strip()
        if not text:
            return []
        sql = """
            SELECT d.token AS token, l AS lex
            FROM ts_debug('english', %s) AS d, unnest(d.lexemes) AS l
            WHERE d.lexemes IS NOT NULL
            LIMIT %s
        """
        with self.connect() as conn:
            rows = conn.execute(sql, (text[:2000], max_tokens)).fetchall()
        return [(str(r["token"]), str(r["lex"])) for r in rows]

    def _search_hybrid(
        self,
        query: str,
        project: str,
        category: str,
        limit: int,
        user: User | None,
        *,
        as_of: str | None = None,
        ranker: str | None = None,
    ) -> list[Memory]:
        cand = max(limit * 3, limit)
        if ranker_name_early(ranker) == "r2":
            from central_brain.intelligence.retrieval2 import settings as _r2s

            cand = max(cand, int(_r2s()["pool"]))
        from central_brain.intelligence.adaptive_retrieval import resolve_hybrid_weights
        from central_brain.intelligence.ranking import (
            annotate_single_list,
            legacy_rank,
            ranker_name,
            rrf_rank,
        )

        weights = resolve_hybrid_weights(self, project)

        # Keyword candidates (may be empty if no FTS tokens)
        kw_rows: list[dict[str, Any]] = []
        fts_query = sanitize_fts_query(query)
        clauses, params = self._search_acl_clauses(user, project, category, as_of)
        if clauses == ["FALSE"]:
            return []

        with self.connect() as conn:
            if fts_query:
                kw_clauses = list(clauses) + [
                    "m.search_vector @@ plainto_tsquery('english', %s)"
                ]
                # Placeholder order follows SQL text: SELECT ts_rank, WHERE ACL, WHERE @@, LIMIT
                kw_params = [fts_query] + list(params) + [fts_query, cand]
                kw_sql = f"""
                    SELECT m.*,
                           ts_rank(m.search_vector, plainto_tsquery('english', %s)) AS kw_rank
                    FROM memories m
                    WHERE {" AND ".join(kw_clauses)}
                    ORDER BY kw_rank DESC
                    LIMIT %s
                """
                kw_rows = list(conn.execute(kw_sql, kw_params).fetchall())

            sem_rows: list[dict[str, Any]] = []
            try:
                qvec = self.embeddings.embed(query)
                qv = Vector(qvec)
                sem_clauses = list(clauses) + [
                    "m.embedding IS NOT NULL",
                    "m.embedding_status = 'ready'",
                ]
                # SELECT distance, WHERE ACL, ORDER BY distance, LIMIT
                sem_params = [qv] + list(params) + [qv, cand]
                sem_sql = f"""
                    SELECT m.*,
                           (m.embedding <=> %s) AS sem_dist
                    FROM memories m
                    WHERE {" AND ".join(sem_clauses)}
                    ORDER BY m.embedding <=> %s
                    LIMIT %s
                """
                sem_rows = list(conn.execute(sem_sql, sem_params).fetchall())
            except Exception as exc:
                logger.warning("Hybrid semantic branch failed: %s", exc)

        by_id: dict[int, Memory] = {}
        kw_scores: dict[int, float] = {}
        sem_scores: dict[int, float] = {}
        kw_order: list[int] = []
        sem_order: list[int] = []

        for r in kw_rows:
            mid = int(r["id"])
            by_id[mid] = self._row_to_memory(r)
            kw_scores[mid] = float(r.get("kw_rank") or 0.0)
            kw_order.append(mid)

        rname = ranker_name(ranker)
        use_rrf = rname in ("rrf", "r2")
        floor_raw = (os.environ.get("MEMORY_SEMANTIC_MIN_SIMILARITY") or "").strip()
        sem_floor = float(floor_raw) if floor_raw else None
        for r in sem_rows:
            mid = int(r["id"])
            dist = float(r.get("sem_dist") if r.get("sem_dist") is not None else 1.0)
            sim = max(0.0, 1.0 - dist)
            if use_rrf and sem_floor is not None and sim < sem_floor:
                continue
            if mid not in by_id:
                by_id[mid] = self._row_to_memory(r)
            sem_scores[mid] = sim
            sem_order.append(mid)

        if not by_id:
            # Fall back to keyword-only ordering path if no candidates
            return annotate_single_list(
                self._search_keyword(query, project, category, limit, user, as_of=as_of),
                "keyword",
            )

        if rname == "r2":
            from central_brain.intelligence.retrieval2 import apply as r2_apply

            ranked = rrf_rank(by_id, kw_order, sem_order, weights, sem_sims=sem_scores)
            return r2_apply(self, query, ranked, limit=limit, user=user)
        if use_rrf:
            ranked = rrf_rank(by_id, kw_order, sem_order, weights, sem_sims=sem_scores)
        else:
            ranked = legacy_rank(by_id, kw_scores, sem_scores, weights)
        return ranked[:limit]
