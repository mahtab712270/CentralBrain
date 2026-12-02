"""Module and module-file repository methods mixed into the Database facade."""

from __future__ import annotations

import logging
from typing import Any, Optional

import psycopg
from pgvector import Vector

from central_brain.db.util import utc_now
from central_brain.embeddings.service import content_hash
from central_brain.models import (
    MODULE_MAX_FILES,
    Module,
    ModuleFile,
    User,
    ValidationError,
    sanitize_fts_query,
    validate_description,
    validate_incorporate_notes,
    validate_module_category,
    validate_module_file_content,
    validate_module_file_kind,
    validate_module_file_path,
    validate_module_slug,
    validate_module_stack,
    validate_module_status,
    validate_module_title,
    validate_module_version,
    validate_project,
)

logger = logging.getLogger(__name__)


class ModulesMixin:
    # --- Modules ---

    def _row_to_module(self, row: Any, file_count: int | None = None) -> Module:
        keys = row.keys() if hasattr(row, "keys") else ()
        count = file_count
        if count is None:
            count = int(row["file_count"]) if "file_count" in keys else 0
        return Module(
            id=row["id"],
            project=row["project"],
            slug=row["slug"],
            title=row["title"],
            description=row["description"],
            category=row["category"],
            stack=row["stack"],
            version=row["version"],
            incorporate_notes=row["incorporate_notes"],
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            file_count=count,
        )

    def _row_to_module_file(self, row: Any) -> ModuleFile:
        return ModuleFile(
            id=row["id"],
            module_id=row["module_id"],
            path=row["path"],
            kind=row["kind"],
            content=row["content"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _file_count(self, conn: psycopg.Connection, module_id: int) -> int:
        return int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM module_files WHERE module_id = %s",
                (module_id,),
            ).fetchone()["c"]
        )

    def _rebuild_module_search_text(
        self, conn: psycopg.Connection, module_id: int
    ) -> None:
        rows = conn.execute(
            """
            SELECT path, content FROM module_files
            WHERE module_id = %s
            ORDER BY LOWER(path)
            """,
            (module_id,),
        ).fetchall()
        parts = [f"{r['path']}\n{r['content']}" for r in rows]
        search_text = "\n\n".join(parts)
        now = utc_now()
        conn.execute(
            "UPDATE modules SET search_text = %s, updated_at = %s WHERE id = %s",
            (search_text, now, module_id),
        )
        self._apply_module_embedding(conn, module_id)

    def _module_embed_text(self, row: Any) -> str:
        """Compact text used for module semantic embeddings."""
        def _get(key: str) -> str:
            try:
                return str(row[key] or "")
            except Exception:
                return ""

        parts = [
            _get("title"),
            _get("description"),
            _get("slug"),
            _get("category"),
            _get("stack"),
            _get("incorporate_notes"),
            _get("search_text")[:8000],
        ]
        return "\n".join(p for p in parts if p).strip()

    def _apply_module_embedding(
        self,
        conn: psycopg.Connection,
        module_id: int,
        *,
        force: bool = False,
    ) -> None:
        """Embed module metadata + search_text; fail-open like memories."""
        row = conn.execute(
            "SELECT * FROM modules WHERE id = %s", (module_id,)
        ).fetchone()
        if row is None:
            return
        text = self._module_embed_text(row)
        if not text:
            return
        svc = self.embeddings
        chash = content_hash(text)
        if not force:
            status = row["embedding_status"] if "embedding_status" in row.keys() else None
            eh = row["embedding_content_hash"] if "embedding_content_hash" in row.keys() else None
            em = row["embedding_model"] if "embedding_model" in row.keys() else None
            ev = row["embedding_version"] if "embedding_version" in row.keys() else None
            if (
                status == "ready"
                and eh == chash
                and em == svc.model_name
                and ev == svc.version
            ):
                return
        conn.execute(
            """
            UPDATE modules
            SET embedding_status = 'pending',
                embedding_content_hash = %s,
                embedding_model = %s,
                embedding_version = %s
            WHERE id = %s
            """,
            (chash, svc.model_name, svc.version, module_id),
        )
        try:
            vector = svc.embed(text)
            conn.execute(
                """
                UPDATE modules
                SET embedding = %s,
                    embedding_status = 'ready',
                    embedding_content_hash = %s,
                    embedding_model = %s,
                    embedding_version = %s
                WHERE id = %s
                """,
                (Vector(vector), chash, svc.model_name, svc.version, module_id),
            )
        except Exception as exc:
            logger.warning(
                "module embedding failed for %s: %s", module_id, type(exc).__name__
            )
            conn.execute(
                """
                UPDATE modules
                SET embedding = NULL,
                    embedding_status = 'failed',
                    embedding_content_hash = %s,
                    embedding_model = %s,
                    embedding_version = %s
                WHERE id = %s
                """,
                (chash, svc.model_name, svc.version, module_id),
            )

    def get_module(self, module_id: int) -> Optional[Module]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM modules WHERE id = %s", (module_id,)
            ).fetchone()
            if row is None:
                return None
            count = self._file_count(conn, module_id)
        return self._row_to_module(row, file_count=count)

    def require_module_access(
        self, user: User, module_id: int, scope: str = "read"
    ) -> Module:
        mod = self.get_module(module_id)
        if mod is None:
            raise KeyError(f"Module {module_id} not found")
        self.require_project_access(user, mod.project, scope)
        return mod

    def list_module_files(self, module_id: int) -> list[ModuleFile]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM module_files
                WHERE module_id = %s
                ORDER BY LOWER(path)
                """,
                (module_id,),
            ).fetchall()
        return [self._row_to_module_file(r) for r in rows]

    def list_module_file_meta(self, module_id: int) -> list[dict[str, Any]]:
        """Paths/kinds only — no file bodies (for ranked selective load)."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, module_id, path, kind
                FROM module_files
                WHERE module_id = %s
                ORDER BY LOWER(path)
                """,
                (module_id,),
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "module_id": int(r["module_id"]),
                "path": r["path"],
                "kind": r["kind"],
            }
            for r in rows
        ]

    def get_module_files_by_ids(self, file_ids: list[int]) -> list[ModuleFile]:
        ids = [int(i) for i in file_ids if i is not None]
        if not ids:
            return []
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM module_files
                WHERE id = ANY(%s)
                ORDER BY LOWER(path)
                """,
                (ids,),
            ).fetchall()
        return [self._row_to_module_file(r) for r in rows]

    def get_module_file(self, file_id: int) -> Optional[ModuleFile]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM module_files WHERE id = %s", (file_id,)
            ).fetchone()
        return self._row_to_module_file(row) if row else None

    def get_module_export(
        self, module_id: int, user: User | None = None
    ) -> dict[str, Any]:
        if user is not None:
            mod = self.require_module_access(user, module_id)
        else:
            mod = self.get_module(module_id)
            if mod is None:
                raise KeyError(f"Module {module_id} not found")
        files = self.list_module_files(module_id)
        return mod.to_dict(include_files=True, files=files)

    def _modules_list_where(
        self,
        user: User,
        project: str = "",
        category: str = "",
        status: str = "active",
        q: str = "",
    ) -> tuple[str, list[Any]] | tuple[None, None]:
        """Build WHERE for module index/count. Returns (None, None) if ACL empty."""
        clauses: list[str] = []
        params: list[Any] = []

        project = project.strip()
        if project:
            self.require_project_access(user, project)
            clauses.append("m.project = %s")
            params.append(project)
        elif not user.is_super_admin:
            allowed = self.accessible_project_names(user)
            if not allowed:
                return None, None
            placeholders = ",".join(["%s"] * len(allowed))
            clauses.append(f"m.project IN ({placeholders})")
            params.extend(allowed)

        category = category.strip()
        if category:
            category = validate_module_category(category)
            clauses.append("m.category = %s")
            params.append(category)

        status = status.strip()
        if status and status != "all":
            status = validate_module_status(status)
            clauses.append("m.status = %s")
            params.append(status)

        q = (q or "").strip()
        if q:
            like = f"%{q}%"
            clauses.append(
                "(m.title ILIKE %s OR m.slug ILIKE %s OR m.project ILIKE %s"
                " OR COALESCE(m.description, '') ILIKE %s)"
            )
            params.extend([like, like, like, like])

        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return where, params

    def list_modules(
        self,
        user: User,
        project: str = "",
        category: str = "",
        status: str = "active",
        limit: int = 100,
        offset: int = 0,
        q: str = "",
        order_by: str = "updated_at",
        order_dir: str = "desc",
    ) -> list[Module]:
        limit = max(1, min(int(limit), 100))
        offset = max(0, int(offset))
        where, params = self._modules_list_where(
            user, project, category, status, q
        )
        if where is None:
            return []
        assert params is not None

        col_map = {
            "id": "m.id",
            "project": "m.project",
            "slug": "m.slug",
            "title": "m.title",
            "category": "m.category",
            "stack": "m.stack",
            "status": "m.status",
            "updated_at": "m.updated_at",
            "file_count": "file_count",
        }
        ob = col_map.get((order_by or "updated_at").strip().lower(), "m.updated_at")
        od = "ASC" if (order_dir or "").strip().lower() == "asc" else "DESC"

        params = list(params)
        params.extend([limit, offset])
        sql = f"""
            SELECT m.*,
                   (SELECT COUNT(*) FROM module_files mf WHERE mf.module_id = m.id)
                     AS file_count
            FROM modules m
            {where}
            ORDER BY {ob} {od}, m.id DESC
            LIMIT %s OFFSET %s
        """
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_module(r) for r in rows]

    def count_modules(
        self,
        user: User,
        project: str = "",
        category: str = "",
        status: str = "active",
        q: str = "",
    ) -> int:
        where, params = self._modules_list_where(
            user, project, category, status, q
        )
        if where is None:
            return 0
        assert params is not None
        sql = f"SELECT COUNT(*) AS c FROM modules m{where}"
        with self.connect() as conn:
            row = conn.execute(sql, params).fetchone()
        return int(row["c"] if row else 0)

    def save_module(
        self,
        project: str,
        slug: str,
        title: str,
        category: str,
        stack: str,
        description: str = "",
        version: str = "1.0.0",
        incorporate_notes: str = "",
        status: str = "active",
        user: User | None = None,
    ) -> Module:
        project = validate_project(project)
        if user is not None:
            self.require_project_access(user, project, "write")
        self.ensure_project(project)
        slug = validate_module_slug(slug)
        title = validate_module_title(title)
        category = validate_module_category(category)
        stack = validate_module_stack(stack)
        description = validate_description(description)
        version = validate_module_version(version)
        incorporate_notes = validate_incorporate_notes(incorporate_notes)
        status = validate_module_status(status)
        now = utc_now()

        with self.connect() as conn:
            existing = conn.execute(
                "SELECT id FROM modules WHERE project = %s AND slug = %s",
                (project, slug),
            ).fetchone()
            if existing:
                raise ValueError(
                    f"Module slug '{slug}' already exists in project '{project}'"
                )
            module_id = self._insert_returning_id(
                conn,
                """
                INSERT INTO modules (
                  project, slug, title, description, category, stack,
                  version, incorporate_notes, status, search_text,
                  created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, '', %s, %s)
                """,
                (
                    project,
                    slug,
                    title,
                    description,
                    category,
                    stack,
                    version,
                    incorporate_notes,
                    status,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM modules WHERE id = %s", (module_id,)
            ).fetchone()
            self._apply_module_embedding(conn, module_id)
            conn.commit()
        return self._row_to_module(row, file_count=0)

    def update_module(
        self,
        module_id: int,
        title: str = "",
        description: str = "",
        category: str = "",
        stack: str = "",
        version: str = "",
        incorporate_notes: str = "",
        status: str = "",
        slug: str = "",
        user: User | None = None,
    ) -> Module:
        if user is not None:
            existing = self.require_module_access(user, module_id, "write")
        else:
            existing = self.get_module(module_id)
            if existing is None:
                raise KeyError(f"Module {module_id} not found")

        new_title = existing.title
        if title is not None and str(title).strip() != "":
            new_title = validate_module_title(str(title))

        new_description = existing.description
        if description is not None and str(description).strip() != "":
            new_description = validate_description(str(description))

        new_category = existing.category
        if category is not None and str(category).strip() != "":
            new_category = validate_module_category(str(category))

        new_stack = existing.stack
        if stack is not None and str(stack).strip() != "":
            new_stack = validate_module_stack(str(stack))

        new_version = existing.version
        if version is not None and str(version).strip() != "":
            new_version = validate_module_version(str(version))

        new_notes = existing.incorporate_notes
        if incorporate_notes is not None and str(incorporate_notes).strip() != "":
            new_notes = validate_incorporate_notes(str(incorporate_notes))

        new_status = existing.status
        if status is not None and str(status).strip() != "":
            new_status = validate_module_status(str(status))

        new_slug = existing.slug
        if slug is not None and str(slug).strip() != "":
            new_slug = validate_module_slug(str(slug))
            if new_slug != existing.slug:
                conflict = self.get_module_by_slug(existing.project, new_slug)
                if conflict and conflict.id != module_id:
                    raise ValueError(
                        f"Module slug '{new_slug}' already exists in project "
                        f"'{existing.project}'"
                    )

        now = utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE modules
                SET slug = %s, title = %s, description = %s, category = %s,
                    stack = %s, version = %s, incorporate_notes = %s,
                    status = %s, updated_at = %s
                WHERE id = %s
                """,
                (
                    new_slug,
                    new_title,
                    new_description,
                    new_category,
                    new_stack,
                    new_version,
                    new_notes,
                    new_status,
                    now,
                    module_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM modules WHERE id = %s", (module_id,)
            ).fetchone()
            count = self._file_count(conn, module_id)
            self._apply_module_embedding(conn, module_id)
            conn.commit()
        return self._row_to_module(row, file_count=count)

    def get_module_by_slug(self, project: str, slug: str) -> Optional[Module]:
        project = validate_project(project)
        slug = validate_module_slug(slug)
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM modules WHERE project = %s AND slug = %s",
                (project, slug),
            ).fetchone()
            if row is None:
                return None
            count = self._file_count(conn, row["id"])
        return self._row_to_module(row, file_count=count)

    def delete_module(self, module_id: int, user: User | None = None) -> bool:
        if user is not None:
            self.require_module_access(user, module_id, "admin")
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM modules WHERE id = %s", (module_id,))
            deleted = cur.rowcount > 0
            conn.commit()
            return deleted

    def save_module_file(
        self,
        module_id: int,
        path: str,
        kind: str,
        content: str,
        user: User | None = None,
    ) -> ModuleFile:
        if user is not None:
            self.require_module_access(user, module_id, "write")
        else:
            if self.get_module(module_id) is None:
                raise KeyError(f"Module {module_id} not found")

        path = validate_module_file_path(path)
        kind = validate_module_file_kind(kind)
        content = validate_module_file_content(content)
        now = utc_now()

        with self.connect() as conn:
            existing = conn.execute(
                """
                SELECT id FROM module_files
                WHERE module_id = %s AND path = %s
                """,
                (module_id, path),
            ).fetchone()
            if existing:
                file_id = int(existing["id"])
                conn.execute(
                    """
                    UPDATE module_files
                    SET kind = %s, content = %s, updated_at = %s
                    WHERE id = %s
                    """,
                    (kind, content, now, file_id),
                )
            else:
                count = self._file_count(conn, module_id)
                if count >= MODULE_MAX_FILES:
                    raise ValueError(
                        f"Module may have at most {MODULE_MAX_FILES} files"
                    )
                file_id = self._insert_returning_id(
                    conn,
                    """
                    INSERT INTO module_files (
                      module_id, path, kind, content, created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (module_id, path, kind, content, now, now),
                )
            self._rebuild_module_search_text(conn, module_id)
            row = conn.execute(
                "SELECT * FROM module_files WHERE id = %s", (file_id,)
            ).fetchone()
            conn.commit()
        return self._row_to_module_file(row)

    def update_module_file(
        self,
        file_id: int,
        path: str = "",
        kind: str = "",
        content: str = "",
        user: User | None = None,
    ) -> ModuleFile:
        existing = self.get_module_file(file_id)
        if existing is None:
            raise KeyError(f"Module file {file_id} not found")
        if user is not None:
            self.require_module_access(user, existing.module_id, "write")

        new_path = existing.path
        if path is not None and str(path).strip() != "":
            new_path = validate_module_file_path(str(path))

        new_kind = existing.kind
        if kind is not None and str(kind).strip() != "":
            new_kind = validate_module_file_kind(str(kind))

        new_content = existing.content
        if content is not None and content != "":
            new_content = validate_module_file_content(content)

        now = utc_now()
        with self.connect() as conn:
            if new_path != existing.path:
                conflict = conn.execute(
                    """
                    SELECT id FROM module_files
                    WHERE module_id = %s AND path = %s AND id != %s
                    """,
                    (existing.module_id, new_path, file_id),
                ).fetchone()
                if conflict:
                    raise ValueError(
                        f"File path '{new_path}' already exists in this module"
                    )
            conn.execute(
                """
                UPDATE module_files
                SET path = %s, kind = %s, content = %s, updated_at = %s
                WHERE id = %s
                """,
                (new_path, new_kind, new_content, now, file_id),
            )
            self._rebuild_module_search_text(conn, existing.module_id)
            row = conn.execute(
                "SELECT * FROM module_files WHERE id = %s", (file_id,)
            ).fetchone()
            conn.commit()
        return self._row_to_module_file(row)

    def delete_module_file(
        self, file_id: int, user: User | None = None
    ) -> bool:
        existing = self.get_module_file(file_id)
        if existing is None:
            return False
        if user is not None:
            self.require_module_access(user, existing.module_id, "admin")
        with self.connect() as conn:
            cur = conn.execute(
                "DELETE FROM module_files WHERE id = %s", (file_id,)
            )
            deleted = cur.rowcount > 0
            if deleted:
                self._rebuild_module_search_text(conn, existing.module_id)
            conn.commit()
            return deleted

    def search_modules(
        self,
        query: str,
        project: str = "",
        category: str = "",
        limit: int = 10,
        user: User | None = None,
        mode: str = "hybrid",
    ) -> list[Module]:
        mode = (mode or "hybrid").strip().lower()
        if mode not in ("keyword", "semantic", "hybrid"):
            mode = "hybrid"
        limit = max(1, min(int(limit), 100))
        q = (query or "").strip()
        if not q:
            return []

        if mode == "keyword":
            return self._search_modules_keyword(
                q, project=project, category=category, limit=limit, user=user
            )
        if mode == "semantic":
            return self._search_modules_semantic(
                q, project=project, category=category, limit=limit, user=user
            )
        return self._search_modules_hybrid(
            q, project=project, category=category, limit=limit, user=user
        )

    def _module_acl_clauses(
        self,
        user: User | None,
        project: str,
        category: str,
    ) -> tuple[list[str], list[Any]]:
        clauses = ["m.status = 'active'"]
        params: list[Any] = []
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
            category = validate_module_category(category)
            clauses.append("m.category = %s")
            params.append(category)
        return clauses, params

    def _search_modules_keyword(
        self,
        query: str,
        *,
        project: str,
        category: str,
        limit: int,
        user: User | None,
    ) -> list[Module]:
        fts_query = sanitize_fts_query(query)
        if not fts_query:
            return []
        clauses, params = self._module_acl_clauses(user, project, category)
        if clauses == ["FALSE"]:
            return []
        clauses.append("m.search_vector @@ plainto_tsquery('english', %s)")
        params.append(fts_query)
        where = " AND ".join(clauses)
        params.extend([fts_query, limit])
        sql = f"""
            SELECT m.*,
                   (SELECT COUNT(*) FROM module_files mf WHERE mf.module_id = m.id)
                     AS file_count
            FROM modules m
            WHERE {where}
            ORDER BY ts_rank(m.search_vector, plainto_tsquery('english', %s)) DESC,
                     m.updated_at DESC
            LIMIT %s
        """
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_module(r) for r in rows]

    def _search_modules_semantic(
        self,
        query: str,
        *,
        project: str,
        category: str,
        limit: int,
        user: User | None,
    ) -> list[Module]:
        clauses, params = self._module_acl_clauses(user, project, category)
        if clauses == ["FALSE"]:
            return []
        clauses.append("m.embedding IS NOT NULL")
        clauses.append("m.embedding_status = 'ready'")
        where = " AND ".join(clauses)
        try:
            qvec = self.embeddings.embed(query)
        except Exception as exc:
            raise ValidationError(
                f"Semantic module search unavailable: embedding failed ({exc})"
            ) from exc
        params_full = list(params) + [Vector(qvec), limit]
        sql = f"""
            SELECT m.*,
                   (SELECT COUNT(*) FROM module_files mf WHERE mf.module_id = m.id)
                     AS file_count
            FROM modules m
            WHERE {where}
            ORDER BY m.embedding <=> %s
            LIMIT %s
        """
        with self.connect() as conn:
            rows = conn.execute(sql, params_full).fetchall()
        return [self._row_to_module(r) for r in rows]

    def _search_modules_hybrid(
        self,
        query: str,
        *,
        project: str,
        category: str,
        limit: int,
        user: User | None,
    ) -> list[Module]:
        """Blend FTS rank + cosine when both hit; empty FTS with tokens → []; no tokens → semantic."""
        fts_query = sanitize_fts_query(query)
        kw = self._search_modules_keyword(
            query, project=project, category=category, limit=max(limit * 3, 20), user=user
        )
        if not kw:
            # Preserve keyword isolation: if FTS had tokens but no hits, do not
            # invent matches via weak/fake embeddings.
            if fts_query:
                return []
            try:
                return self._search_modules_semantic(
                    query,
                    project=project,
                    category=category,
                    limit=limit,
                    user=user,
                )
            except Exception:
                return []

        try:
            sem = self._search_modules_semantic(
                query,
                project=project,
                category=category,
                limit=max(limit * 3, 20),
                user=user,
            )
        except ValidationError:
            return kw[:limit]
        except Exception:
            return kw[:limit]

        if not sem:
            return kw[:limit]

        # Reciprocal rank fusion
        scores: dict[int, float] = {}
        by_id: dict[int, Module] = {}
        for i, m in enumerate(kw):
            scores[m.id] = scores.get(m.id, 0.0) + 1.0 / (60 + i)
            by_id[m.id] = m
        for i, m in enumerate(sem):
            scores[m.id] = scores.get(m.id, 0.0) + 1.0 / (60 + i)
            by_id[m.id] = m
        ranked = sorted(scores.items(), key=lambda x: -x[1])
        return [by_id[mid] for mid, _ in ranked[:limit]]
