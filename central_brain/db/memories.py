"""Memory repository methods mixed into the Database facade."""

from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timezone
from typing import Any, Optional

import psycopg
from pgvector import Vector

from central_brain.db.util import utc_now
from central_brain.embeddings.service import content_hash
from central_brain.models import (
    CONTEXT_LIMIT,
    SOURCE_AUTHORITY,
    Memory,
    MemoryVersion,
    User,
    ValidationError,
    check_memory_admission,
    confidence_for_source,
    validate_category,
    validate_content,
    validate_evidence,
    validate_importance,
    validate_project,
    validate_scope,
    validate_source,
    validate_stability,
    validate_status,
    validate_timestamp,
    validate_verification_status,
)

logger = logging.getLogger(__name__)

MEMORY_VERSION_EXCLUDE = frozenset({"embedding", "search_vector", "claims_checked_hash"})


class MemoriesMixin:
    def claims_pending(self, memory_id: int) -> bool:
        """True when llm_enrich has not checked the current content of this memory."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT content, claims_checked_hash FROM memories WHERE id = %s",
                (int(memory_id),),
            ).fetchone()
        if row is None:
            return False
        return row["claims_checked_hash"] != content_hash(row["content"] or "")

    def mark_claims_checked(self, memory_id: int) -> None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT content FROM memories WHERE id = %s", (int(memory_id),)
            ).fetchone()
            if row is None:
                return
            conn.execute(
                "UPDATE memories SET claims_checked_hash = %s WHERE id = %s",
                (content_hash(row["content"] or ""), int(memory_id)),
            )
            conn.commit()

    def _row_to_memory(self, row: Any) -> Memory:
        keys = row.keys() if hasattr(row, "keys") else ()

        def _opt(name: str) -> Optional[str]:
            if name not in keys:
                return None
            val = row[name]
            return None if val is None else str(val)

        def _int(name: str, default: int = 0) -> int:
            if name not in keys or row[name] is None:
                return default
            return int(row[name])

        evidence: Any = row["evidence"] if "evidence" in keys else []
        if isinstance(evidence, str):
            try:
                evidence = json.loads(evidence)
            except ValueError:
                evidence = []
        if not isinstance(evidence, list):
            evidence = []

        return Memory(
            id=row["id"],
            project=row["project"],
            category=row["category"],
            content=row["content"],
            importance=row["importance"],
            confidence=row["confidence"],
            source=row["source"],
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            superseded_by=row["superseded_by"],
            embedding_status=_opt("embedding_status"),
            embedding_model=_opt("embedding_model"),
            embedding_version=_opt("embedding_version"),
            embedding_content_hash=_opt("embedding_content_hash"),
            retrieval_count=_int("retrieval_count"),
            context_count=_int("context_count"),
            reasoning_count=_int("reasoning_count"),
            useful_count=_int("useful_count"),
            dismissed_count=_int("dismissed_count"),
            last_retrieved_at=_opt("last_retrieved_at"),
            last_used_at=_opt("last_used_at"),
            scope=_opt("scope") or "",
            evidence=evidence,
            valid_from=_opt("valid_from"),
            valid_until=_opt("valid_until"),
            verification_status=_opt("verification_status") or "unverified",
            last_verified_at=_opt("last_verified_at"),
            stability=_opt("stability") or "moderate",
            author_user_id=_int("author_user_id") or None,
        )

    def _record_version(
        self,
        conn: psycopg.Connection,
        memory_id: int,
        change_kind: str,
        *,
        reason: str = "",
        actor_user_id: int | None = None,
    ) -> int:
        """Snapshot the current row into memory_versions (same transaction as the write)."""
        row = conn.execute("SELECT * FROM memories WHERE id = %s", (memory_id,)).fetchone()
        if row is None:
            return 0
        snapshot = {
            k: v for k, v in dict(row).items() if k not in MEMORY_VERSION_EXCLUDE
        }
        nxt = conn.execute(
            "SELECT COALESCE(MAX(version), 0) + 1 AS v FROM memory_versions WHERE memory_id = %s",
            (memory_id,),
        ).fetchone()
        version = int(nxt["v"]) if nxt else 1
        conn.execute(
            """
            INSERT INTO memory_versions (
              memory_id, version, snapshot, change_kind, reason, actor_user_id, created_at
            ) VALUES (%s, %s, %s::jsonb, %s, %s, %s, %s)
            """,
            (
                memory_id,
                version,
                json.dumps(snapshot, default=str),
                change_kind,
                (reason or "")[:1000],
                actor_user_id,
                utc_now(),
            ),
        )
        return version

    def list_memory_versions(self, memory_id: int, limit: int = 50) -> list[MemoryVersion]:
        limit = max(1, min(int(limit), 200))
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM memory_versions WHERE memory_id = %s
                ORDER BY version DESC LIMIT %s
                """,
                (memory_id, limit),
            ).fetchall()
        out: list[MemoryVersion] = []
        for r in rows:
            snap = r["snapshot"]
            if isinstance(snap, str):
                try:
                    snap = json.loads(snap)
                except ValueError:
                    snap = {}
            out.append(
                MemoryVersion(
                    id=int(r["id"]),
                    memory_id=int(r["memory_id"]),
                    version=int(r["version"]),
                    snapshot=dict(snap or {}),
                    change_kind=r["change_kind"],
                    reason=r["reason"] or "",
                    actor_user_id=r["actor_user_id"],
                    created_at=r["created_at"],
                )
            )
        return out

    def embedding_needs_refresh(self, row: Any) -> bool:
        """True when the stored vector is missing, failed, from another model/version, or stale."""
        svc = self.embeddings
        if row.get("embedding") is None or row.get("embedding_status") != "ready":
            return True
        if row.get("embedding_model") != svc.model_name or row.get("embedding_version") != svc.version:
            return True
        return row.get("embedding_content_hash") != content_hash(row.get("content") or "")

    def embedding_pending_ids(
        self,
        *,
        project: str | None = None,
        force: bool = False,
    ) -> list[int]:
        """Ids needing (re)embedding; shared by reindex_embeddings.py and reprocess."""
        where = "WHERE project = %s" if project else ""
        params: tuple[Any, ...] = (project,) if project else ()
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, content, embedding IS NOT NULL AS has_vec, embedding_status,
                       embedding_model, embedding_version, embedding_content_hash
                FROM memories {where}
                ORDER BY id
                """,
                params,
            ).fetchall()
        out: list[int] = []
        for r in rows:
            row = dict(r)
            row["embedding"] = True if row.pop("has_vec") else None
            if force or self.embedding_needs_refresh(row):
                out.append(int(r["id"]))
        return out

    def _apply_embedding(
        self,
        conn: psycopg.Connection,
        memory_id: int,
        content: str,
        *,
        force: bool = False,
    ) -> None:
        """Generate and store embedding; on failure mark failed without raising."""
        svc = self.embeddings
        chash = content_hash(content)
        if not force:
            row = conn.execute(
                """
                SELECT embedding_content_hash, embedding_model, embedding_version,
                       embedding_status
                FROM memories WHERE id = %s
                """,
                (memory_id,),
            ).fetchone()
            if (
                row
                and row["embedding_status"] == "ready"
                and row["embedding_content_hash"] == chash
                and row["embedding_model"] == svc.model_name
                and row["embedding_version"] == svc.version
            ):
                return

        conn.execute(
            """
            UPDATE memories
            SET embedding_status = 'pending',
                embedding_content_hash = %s,
                embedding_model = %s,
                embedding_version = %s
            WHERE id = %s
            """,
            (chash, svc.model_name, svc.version, memory_id),
        )
        try:
            vector = svc.embed(content)
            conn.execute(
                """
                UPDATE memories
                SET embedding = %s,
                    embedding_status = 'ready',
                    embedding_content_hash = %s,
                    embedding_model = %s,
                    embedding_version = %s
                WHERE id = %s
                """,
                (Vector(vector), chash, svc.model_name, svc.version, memory_id),
            )
        except Exception as exc:
            logger.warning(
                "Semantic indexing failed for memory %s: %s", memory_id, exc
            )
            conn.execute(
                """
                UPDATE memories
                SET embedding = NULL,
                    embedding_status = 'failed',
                    embedding_content_hash = %s,
                    embedding_model = %s,
                    embedding_version = %s
                WHERE id = %s
                """,
                (chash, svc.model_name, svc.version, memory_id),
            )

    # --- Memories ---

    def get(self, memory_id: int) -> Optional[Memory]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM memories WHERE id = %s", (memory_id,)
            ).fetchone()
        return self._row_to_memory(row) if row else None

    def _stamp_created_via(self, conn: Any, memory_id: int) -> None:
        """Phase 11.2 attribution: mcp / api / ui (set per request by rbac)."""
        from central_brain.rbac import current_via

        via = current_via()
        if not via:
            return
        try:
            conn.execute("SAVEPOINT cb_via")
            conn.execute("UPDATE memories SET created_via = %s WHERE id = %s", (via, memory_id))
            conn.execute("RELEASE SAVEPOINT cb_via")
        except Exception:  # noqa: BLE001 - column absent on older schema
            conn.execute("ROLLBACK TO SAVEPOINT cb_via")

    def require_memory_access(
        self, user: User, memory_id: int, scope: str = "read"
    ) -> Memory:
        mem = self.get(memory_id)
        if mem is None:
            raise KeyError(f"Memory {memory_id} not found")
        self.require_project_access(user, mem.project, scope)
        return mem

    def save(
        self,
        project: str,
        category: str,
        content: str,
        importance: int = 3,
        source: str = "ai_inferred",
        status: str = "active",
        confidence: float | None = None,
        user: User | None = None,
        *,
        scope: str | None = None,
        evidence: Any = None,
        valid_from: str | None = None,
        valid_until: str | None = None,
        stability: str | None = None,
        verification_status: str | None = None,
        reason: str = "",
    ) -> Memory:
        project = validate_project(project)
        if user is not None:
            self.require_project_access(user, project, "write")
            self.require_direct_write_allowed(user, project)  # Phase 11.2 bot draft policy
        self.ensure_project(project)
        category = validate_category(category)
        content = validate_content(content)
        importance = validate_importance(importance)
        source = validate_source(source)
        status = validate_status(status)
        check_memory_admission(content, source)
        scope_v = validate_scope(scope)
        evidence_v = validate_evidence(evidence)
        stability_v = validate_stability(stability)
        default_verif = "verified" if source == "developer_confirmed" else "unverified"
        verif_v = validate_verification_status(verification_status or default_verif)
        conf = confidence if confidence is not None else confidence_for_source(source)
        now = utc_now()
        vf = validate_timestamp(valid_from, "valid_from") or now
        vu = validate_timestamp(valid_until, "valid_until")
        if vu is not None and vu <= vf:
            raise ValidationError("valid_until must be after valid_from")
        verified_at = now if verif_v == "verified" else None
        author_id = user.id if user is not None else None

        with self.connect() as conn:
            memory_id = self._insert_returning_id(
                conn,
                """
                INSERT INTO memories (
                  project, category, content, importance, confidence,
                  source, status, created_at, updated_at, superseded_by,
                  scope, evidence, valid_from, valid_until, verification_status,
                  last_verified_at, stability, author_user_id
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NULL,
                          %s, %s::jsonb, %s, %s, %s, %s, %s, %s)
                """,
                (
                    project, category, content, importance, conf, source, status, now, now,
                    scope_v, json.dumps(evidence_v), vf, vu, verif_v,
                    verified_at, stability_v, author_id,
                ),
            )
            self._apply_embedding(conn, memory_id, content)
            self._stamp_created_via(conn, memory_id)
            self._record_version(
                conn, memory_id, "create", reason=reason, actor_user_id=author_id
            )
            row = conn.execute(
                "SELECT * FROM memories WHERE id = %s", (memory_id,)
            ).fetchone()
            conn.commit()
        self._notify_write(memory_id, "create")
        return self._row_to_memory(row)

    def update(
        self,
        memory_id: int,
        content: str = "",
        importance: str | int = "",
        status: str = "",
        source: str = "",
        confidence: float | None = None,
        user: User | None = None,
        *,
        scope: str | None = None,
        evidence: Any = None,
        valid_until: str | None = None,
        stability: str | None = None,
        reason: str = "",
        change_kind: str | None = None,
    ) -> Memory:
        if user is not None:
            existing = self.require_memory_access(user, memory_id, "write")
            self.require_direct_write_allowed(user, existing.project)
        else:
            existing = self.get(memory_id)
            if existing is None:
                raise KeyError(f"Memory {memory_id} not found")

        new_content = existing.content
        if content is not None and str(content).strip() != "":
            new_content = validate_content(str(content))

        new_importance = existing.importance
        if importance is not None and str(importance).strip() != "":
            new_importance = validate_importance(importance)

        new_status = existing.status
        if status is not None and str(status).strip() != "":
            new_status = validate_status(str(status))

        new_source = existing.source
        new_confidence = existing.confidence
        if source is not None and str(source).strip() != "":
            new_source = validate_source(str(source))
            new_confidence = (
                float(confidence)
                if confidence is not None
                else confidence_for_source(new_source)
            )
        elif confidence is not None:
            new_confidence = float(confidence)

        if new_content != existing.content or new_source != existing.source:
            check_memory_admission(new_content, new_source)

        new_scope = existing.scope if scope is None else validate_scope(scope)
        new_evidence = existing.evidence if evidence is None else validate_evidence(evidence)
        new_stability = existing.stability if stability is None else validate_stability(stability)
        new_valid_until = existing.valid_until
        if valid_until is not None:
            new_valid_until = validate_timestamp(valid_until, "valid_until")
            if (
                new_valid_until is not None
                and existing.valid_from
                and new_valid_until <= existing.valid_from
            ):
                raise ValidationError("valid_until must be after valid_from")

        content_changed = new_content != existing.content
        claim_changed = (
            content_changed
            or new_importance != existing.importance
            or new_source != existing.source
            or new_scope != existing.scope
            or new_evidence != existing.evidence
            or new_stability != existing.stability
            or new_valid_until != existing.valid_until
        )
        kind = change_kind or (
            "status" if new_status != existing.status and not claim_changed else "update"
        )

        now = utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE memories
                SET content = %s, importance = %s, status = %s,
                    source = %s, confidence = %s, updated_at = %s,
                    scope = %s, evidence = %s::jsonb, stability = %s, valid_until = %s
                WHERE id = %s
                """,
                (
                    new_content,
                    new_importance,
                    new_status,
                    new_source,
                    new_confidence,
                    now,
                    new_scope,
                    json.dumps(new_evidence),
                    new_stability,
                    new_valid_until,
                    memory_id,
                ),
            )
            if content_changed:
                self._apply_embedding(conn, memory_id, new_content)
            self._record_version(
                conn,
                memory_id,
                kind,
                reason=reason,
                actor_user_id=user.id if user is not None else None,
            )
            row = conn.execute(
                "SELECT * FROM memories WHERE id = %s", (memory_id,)
            ).fetchone()
            conn.commit()
        self._notify_write(memory_id, kind)
        return self._row_to_memory(row)

    def supersede(
        self,
        memory_id: int,
        replacement_content: str,
        user: User | None = None,
        *,
        reason: str = "",
        evidence: Any = None,
        scope: str | None = None,
        stability: str | None = None,
        source: str | None = None,
        effective_at: str | None = None,
    ) -> dict[str, Any]:
        """Close the old claim (valid_until) and open the replacement (valid_from)."""
        if user is not None:
            existing = self.require_memory_access(user, memory_id, "write")
            self.require_direct_write_allowed(user, existing.project)
        else:
            existing = self.get(memory_id)
            if existing is None:
                raise KeyError(f"Memory {memory_id} not found")
        if existing.status == "superseded":
            raise ValueError(f"Memory {memory_id} is already superseded")

        replacement_content = validate_content(replacement_content)
        new_source = validate_source(source) if source else existing.source
        check_memory_admission(replacement_content, new_source)
        new_scope = existing.scope if scope is None else validate_scope(scope)
        new_evidence = validate_evidence(evidence)
        new_stability = existing.stability if stability is None else validate_stability(stability)
        new_conf = (
            confidence_for_source(new_source) if source else existing.confidence
        )
        verif = "verified" if new_source == "developer_confirmed" else "unverified"
        now = utc_now()
        eff = validate_timestamp(effective_at, "effective_at") or now
        if existing.valid_from and eff < existing.valid_from:
            if effective_at:
                raise ValidationError("effective_at must not be before the old memory's valid_from")
            eff = existing.valid_from
        actor = user.id if user is not None else None

        with self.connect() as conn:
            new_id = self._insert_returning_id(
                conn,
                """
                INSERT INTO memories (
                  project, category, content, importance, confidence,
                  source, status, created_at, updated_at, superseded_by,
                  scope, evidence, valid_from, valid_until, verification_status,
                  last_verified_at, stability, author_user_id
                ) VALUES (%s, %s, %s, %s, %s, %s, 'active', %s, %s, NULL,
                          %s, %s::jsonb, %s, NULL, %s, %s, %s, %s)
                """,
                (
                    existing.project,
                    existing.category,
                    replacement_content,
                    existing.importance,
                    new_conf,
                    new_source,
                    now,
                    now,
                    new_scope,
                    json.dumps(new_evidence),
                    eff,
                    verif,
                    now if verif == "verified" else None,
                    new_stability,
                    actor,
                ),
            )
            self._apply_embedding(conn, new_id, replacement_content)
            self._stamp_created_via(conn, new_id)
            conn.execute(
                """
                UPDATE memories
                SET status = 'superseded', superseded_by = %s, updated_at = %s,
                    valid_until = %s
                WHERE id = %s
                """,
                (new_id, now, eff, memory_id),
            )
            self._record_version(
                conn, new_id, "supersede", reason=reason or f"supersedes #{memory_id}",
                actor_user_id=actor,
            )
            self._record_version(
                conn, memory_id, "superseded", reason=reason or f"superseded by #{new_id}",
                actor_user_id=actor,
            )
            old_row = conn.execute(
                "SELECT * FROM memories WHERE id = %s", (memory_id,)
            ).fetchone()
            new_row = conn.execute(
                "SELECT * FROM memories WHERE id = %s", (new_id,)
            ).fetchone()
            conn.commit()
        self._notify_write(new_id, "supersede")

        return {
            "old": self._row_to_memory(old_row).to_dict(),
            "new": self._row_to_memory(new_row).to_dict(),
        }

    def mark_superseded(
        self,
        old_id: int,
        by_id: int,
        *,
        reason: str = "",
        user: User | None = None,
    ) -> dict[str, Any]:
        """Supersede old_id by an already-existing memory by_id (no new row)."""
        old = self.require_memory_access(user, old_id, "write") if user else self.get(old_id)
        new = self.require_memory_access(user, by_id, "write") if user else self.get(by_id)
        if old is None or new is None:
            raise KeyError("Memory not found")
        if old.project != new.project:
            raise ValidationError("Both memories must be in the same project")
        if old_id == by_id:
            raise ValidationError("A memory cannot supersede itself")
        if old.status == "superseded":
            raise ValueError(f"Memory {old_id} is already superseded")
        now = utc_now()
        eff = new.valid_from or now
        if old.valid_from and eff < old.valid_from:
            eff = max(now, old.valid_from)
        actor = user.id if user is not None else None
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE memories
                SET status = 'superseded', superseded_by = %s, updated_at = %s,
                    valid_until = %s
                WHERE id = %s
                """,
                (by_id, now, eff, old_id),
            )
            self._record_version(
                conn, old_id, "superseded", reason=reason or f"superseded by #{by_id}",
                actor_user_id=actor,
            )
            old_row = conn.execute("SELECT * FROM memories WHERE id = %s", (old_id,)).fetchone()
            new_row = conn.execute("SELECT * FROM memories WHERE id = %s", (by_id,)).fetchone()
            conn.commit()
        return {
            "old": self._row_to_memory(old_row).to_dict(),
            "new": self._row_to_memory(new_row).to_dict(),
        }

    def verify(
        self,
        memory_id: int,
        *,
        status: str = "verified",
        evidence: Any = None,
        reason: str = "",
        user: User | None = None,
    ) -> Memory:
        """Set verification_status and optionally append evidence (versioned)."""
        existing = (
            self.require_memory_access(user, memory_id, "write") if user else self.get(memory_id)
        )
        if existing is None:
            raise KeyError(f"Memory {memory_id} not found")
        verif = validate_verification_status(status)
        added = validate_evidence(evidence)
        merged = list(existing.evidence or [])
        seen = {(e.get("kind"), e.get("ref"), e.get("excerpt")) for e in merged}
        for item in added:
            key = (item["kind"], item["ref"], item["excerpt"])
            if key not in seen:
                merged.append(item)
                seen.add(key)
        if len(merged) > 20:
            merged = merged[-20:]
        now = utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE memories
                SET verification_status = %s, last_verified_at = %s,
                    evidence = %s::jsonb, updated_at = %s
                WHERE id = %s
                """,
                (verif, now, json.dumps(merged), now, memory_id),
            )
            self._record_version(
                conn, memory_id, "verify", reason=reason or verif,
                actor_user_id=user.id if user is not None else None,
            )
            row = conn.execute("SELECT * FROM memories WHERE id = %s", (memory_id,)).fetchone()
            conn.commit()
        return self._row_to_memory(row)

    def history(self, memory_id: int, *, user: User | None = None) -> dict[str, Any]:
        """Supersede chain (oldest → newest) plus version rows for the requested memory."""
        mem = self.require_memory_access(user, memory_id) if user else self.get(memory_id)
        if mem is None:
            raise KeyError(f"Memory {memory_id} not found")
        chain: list[Memory] = [mem]
        seen = {mem.id}
        with self.connect() as conn:
            cur_id = mem.id
            while True:
                row = conn.execute(
                    "SELECT * FROM memories WHERE superseded_by = %s ORDER BY id LIMIT 1",
                    (cur_id,),
                ).fetchone()
                if row is None or int(row["id"]) in seen:
                    break
                prev = self._row_to_memory(row)
                chain.insert(0, prev)
                seen.add(prev.id)
                cur_id = prev.id
            nxt = mem.superseded_by
            while nxt and nxt not in seen:
                row = conn.execute("SELECT * FROM memories WHERE id = %s", (nxt,)).fetchone()
                if row is None:
                    break
                m = self._row_to_memory(row)
                chain.append(m)
                seen.add(m.id)
                nxt = m.superseded_by
        current = next((m for m in reversed(chain) if m.status == "active"), None)
        return {
            "memory_id": memory_id,
            "current_id": current.id if current else None,
            "chain": [
                {
                    "id": m.id,
                    "content": m.content,
                    "status": m.status,
                    "scope": m.scope,
                    "valid_from": m.valid_from,
                    "valid_until": m.valid_until,
                    "verification_status": m.verification_status,
                    "source": m.source,
                    "superseded_by": m.superseded_by,
                }
                for m in chain
            ],
            "versions": [v.to_dict() for v in self.list_memory_versions(memory_id)],
        }

    def delete(self, memory_id: int, user: User | None = None) -> bool:
        if user is not None:
            self.require_memory_access(user, memory_id, "admin")
        with self.connect() as conn:
            conn.execute(
                "UPDATE memories SET superseded_by = NULL WHERE superseded_by = %s",
                (memory_id,),
            )
            cur = conn.execute("DELETE FROM memories WHERE id = %s", (memory_id,))
            deleted = cur.rowcount > 0
            conn.commit()
            return deleted

    def _memories_list_where(
        self,
        user: User,
        project: str = "",
        status: str = "active",
        q: str = "",
    ) -> tuple[str, list[Any]] | tuple[None, None]:
        """Build WHERE for memory index/count. Returns (None, None) if ACL empty."""
        clauses: list[str] = []
        params: list[Any] = []

        project = project.strip()
        if project:
            self.require_project_access(user, project)
            clauses.append("project = %s")
            params.append(project)
        elif not user.is_super_admin:
            allowed = self.accessible_project_names(user)
            if not allowed:
                return None, None
            placeholders = ",".join(["%s"] * len(allowed))
            clauses.append(f"project IN ({placeholders})")
            params.extend(allowed)

        status = status.strip()
        if status and status != "all":
            status = validate_status(status)
            clauses.append("status = %s")
            params.append(status)

        q = (q or "").strip()
        if q:
            like = f"%{q}%"
            clauses.append(
                "(content ILIKE %s OR project ILIKE %s OR category ILIKE %s)"
            )
            params.extend([like, like, like])

        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return where, params

    def list_memories(
        self,
        user: User,
        project: str = "",
        status: str = "active",
        limit: int = 100,
        offset: int = 0,
        q: str = "",
        order_by: str = "updated_at",
        order_dir: str = "desc",
    ) -> list[Memory]:
        """List memories for Index / DataTables, scoped by assignment."""
        limit = max(1, min(int(limit), 100))
        offset = max(0, int(offset))
        where, params = self._memories_list_where(user, project, status, q)
        if where is None:
            return []
        assert params is not None

        col_map = {
            "id": "id",
            "project": "project",
            "category": "category",
            "importance": "importance",
            "status": "status",
            "updated_at": "updated_at",
        }
        ob = col_map.get((order_by or "updated_at").strip().lower(), "updated_at")
        od = "ASC" if (order_dir or "").strip().lower() == "asc" else "DESC"

        params = list(params)
        params.extend([limit, offset])
        sql = f"""
            SELECT * FROM memories
            {where}
            ORDER BY {ob} {od}, id DESC
            LIMIT %s OFFSET %s
        """
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_memory(r) for r in rows]

    def count_memories(
        self,
        user: User,
        project: str = "",
        status: str = "active",
        q: str = "",
    ) -> int:
        where, params = self._memories_list_where(user, project, status, q)
        if where is None:
            return 0
        assert params is not None
        sql = f"SELECT COUNT(*) AS c FROM memories{where}"
        with self.connect() as conn:
            row = conn.execute(sql, params).fetchone()
        return int(row["c"] if row else 0)

    def context(
        self,
        project: str,
        limit: int = CONTEXT_LIMIT,
        user: User | None = None,
        focus_query: str = "",
    ) -> list[Memory]:
        """Top active memories for a project; focus_query hits (hybrid) rank first."""
        project = validate_project(project)
        if user is not None:
            self.require_project_access(user, project)
        limit = max(1, min(int(limit), 50))

        category_rank = {
            "architecture": 1,
            "decision": 2,
            "business_rule": 3,
            "convention": 4,
            "bug": 5,
            "database": 6,
            "api": 7,
            "infrastructure": 8,
            "workflow": 9,
            "preference": 10,
        }

        now = utc_now()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM memories
                WHERE project = %s AND status = 'active'
                  AND (valid_from IS NULL OR valid_from <= %s)
                  AND (valid_until IS NULL OR valid_until > %s)
                """,
                (project, now, now),
            ).fetchall()
        memories = [self._row_to_memory(r) for r in rows]

        def _recency(updated_at: str) -> float:
            try:
                raw = (updated_at or "").replace("Z", "+00:00")
                dt = datetime.fromisoformat(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                days = max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0)
                return math.exp(-days / 30.0)
            except Exception:
                return 0.5

        def _score(m: Memory) -> tuple:
            auth = SOURCE_AUTHORITY.get(m.source, 0)
            confirmed = 1 if m.source == "developer_confirmed" else 0
            cat = category_rank.get(m.category, 11)
            # Soft demote low importance unless developer_confirmed
            importance_eff = m.importance
            if m.importance <= 2 and m.source != "developer_confirmed":
                importance_eff = m.importance - 1
            return (
                -confirmed,
                cat,
                -auth,
                -importance_eff,
                -float(m.confidence),
                -_recency(m.updated_at),
                m.id,
            )

        memories.sort(key=_score)

        focus = (focus_query or "").strip()
        if focus:
            try:
                hits = self.search(
                    focus, project=project, limit=limit, user=user, mode="hybrid"
                )
            except Exception as exc:
                logger.warning("context focus search failed: %s", type(exc).__name__)
                hits = []
            active_ids = {m.id for m in memories}
            focus_ids = [
                h.id for h in hits if h.id in active_ids and h.status == "active"
            ]
            if focus_ids:
                rank = {mid: i for i, mid in enumerate(focus_ids)}
                boosted = sorted(
                    (m for m in memories if m.id in rank), key=lambda m: rank[m.id]
                )
                rest = [m for m in memories if m.id not in rank]
                memories = boosted + rest

        from central_brain.intelligence.conflicts import resolve_for_retrieval

        return resolve_for_retrieval(self, memories[:limit])

    def record_memory_decision(
        self,
        *,
        project: str,
        candidate_content: str,
        candidate_source: str | None,
        action: str,
        reason: str,
        confidence: float | None,
        existing_memory_id: int | None,
        resulting_memory_id: int | None,
        user_id: int | None,
    ) -> int:
        now = utc_now()
        with self.connect() as conn:
            row = conn.execute(
                """
                INSERT INTO memory_decisions (
                  project, candidate_content, candidate_source, action, reason,
                  confidence, existing_memory_id, resulting_memory_id, user_id, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    project,
                    candidate_content,
                    candidate_source,
                    action,
                    reason,
                    confidence,
                    existing_memory_id,
                    resulting_memory_id,
                    user_id,
                    now,
                ),
            ).fetchone()
            conn.commit()
        return int(row["id"])

    def record_memory_usage(
        self,
        memory_ids: list[int],
        *,
        event: str,
        user: User | None = None,
        session_id: str | None = None,
        emit_experience: bool = True,
    ) -> None:
        """Increment usage counters. event: retrieved|context|reasoning|useful|dismissed."""
        if not memory_ids:
            return
        col_map = {
            "retrieved": "retrieval_count",
            "context": "context_count",
            "reasoning": "reasoning_count",
            "useful": "useful_count",
            "dismissed": "dismissed_count",
        }
        col = col_map.get(event)
        if col is None:
            raise ValidationError(f"Invalid usage event '{event}'")
        now = utc_now()
        # ACL: only touch memories the user can access
        ids = [int(i) for i in memory_ids if int(i) > 0]
        if not ids:
            return
        touched: list[tuple[int, str]] = []
        with self.connect() as conn:
            for mid in ids:
                row = conn.execute(
                    "SELECT id, project FROM memories WHERE id = %s", (mid,)
                ).fetchone()
                if row is None:
                    continue
                if user is not None and not self.can_access_project(user, row["project"]):
                    continue
                sets = [f"{col} = COALESCE({col}, 0) + 1"]
                params: list[Any] = []
                if event == "retrieved":
                    sets.append("last_retrieved_at = %s")
                    params.append(now)
                if event in ("retrieved", "context", "reasoning", "useful"):
                    sets.append("last_used_at = %s")
                    params.append(now)
                params.append(mid)
                conn.execute(
                    f"UPDATE memories SET {', '.join(sets)} WHERE id = %s",
                    params,
                )
                touched.append((int(row["id"]), str(row["project"])))
            conn.commit()
        if emit_experience and touched:
            from central_brain.models import USAGE_TO_EXPERIENCE

            exp_type = USAGE_TO_EXPERIENCE.get(event)
            if exp_type:
                for mid, project in touched:
                    try:
                        self.record_experience_event(
                            project=project,
                            event_type=exp_type,
                            source="implicit",
                            memory_id=mid,
                            session_id=session_id,
                            user=user,
                            metadata={"usage_event": event},
                        )
                    except Exception:
                        logger.debug(
                            "experience emit failed for memory %s event %s",
                            mid,
                            event,
                            exc_info=True,
                        )

    def project_memory_stats(self, project: str, *, user: User | None = None) -> dict[str, Any]:
        project = validate_project(project)
        if user is not None:
            self.require_project_access(user, project)
        with self.connect() as conn:
            total = conn.execute(
                "SELECT COUNT(*) AS c FROM memories WHERE project = %s", (project,)
            ).fetchone()["c"]
            active = conn.execute(
                "SELECT COUNT(*) AS c FROM memories WHERE project = %s AND status = 'active'",
                (project,),
            ).fetchone()["c"]
            low_conf = conn.execute(
                """
                SELECT COUNT(*) AS c FROM memories
                WHERE project = %s AND status = 'active' AND confidence < 0.6
                """,
                (project,),
            ).fetchone()["c"]
            superseded = conn.execute(
                "SELECT COUNT(*) AS c FROM memories WHERE project = %s AND status = 'superseded'",
                (project,),
            ).fetchone()["c"]
            links = conn.execute(
                """
                SELECT relationship, COUNT(*) AS c FROM memory_links
                WHERE project = %s GROUP BY relationship
                """,
                (project,),
            ).fetchall()
            by_cat_rows = conn.execute(
                """
                SELECT category, COUNT(*) AS c FROM memories
                WHERE project = %s AND status = 'active'
                GROUP BY category
                ORDER BY c DESC, category
                """,
                (project,),
            ).fetchall()
            by_imp_rows = conn.execute(
                """
                SELECT importance, COUNT(*) AS c FROM memories
                WHERE project = %s AND status = 'active'
                GROUP BY importance
                ORDER BY importance
                """,
                (project,),
            ).fetchall()
            by_emb_rows = conn.execute(
                """
                SELECT COALESCE(embedding_status, 'null') AS embedding_status, COUNT(*) AS c
                FROM memories
                WHERE project = %s AND status = 'active'
                GROUP BY COALESCE(embedding_status, 'null')
                ORDER BY c DESC
                """,
                (project,),
            ).fetchall()
        by_rel = {r["relationship"]: int(r["c"]) for r in links}
        by_importance = {str(i): 0 for i in range(1, 6)}
        for r in by_imp_rows:
            by_importance[str(int(r["importance"]))] = int(r["c"])
        return {
            "project": project,
            "total_memories": int(total),
            "active_memories": int(active),
            "superseded_memories": int(superseded),
            "low_confidence_memories": int(low_conf),
            "relationships": by_rel,
            "total_relationships": sum(by_rel.values()),
            "by_category": {r["category"]: int(r["c"]) for r in by_cat_rows},
            "by_importance": by_importance,
            "by_embedding_status": {
                r["embedding_status"]: int(r["c"]) for r in by_emb_rows
            },
        }

    def project_memory_graph(
        self,
        project: str,
        *,
        user: User | None = None,
        limit_nodes: int = 150,
    ) -> dict[str, Any]:
        """Active memories + links for Cognitive viz (capped node set)."""
        project = validate_project(project)
        if user is not None:
            self.require_project_access(user, project)
        limit = max(1, min(int(limit_nodes), 500))
        with self.connect() as conn:
            total_active = conn.execute(
                """
                SELECT COUNT(*) AS c FROM memories
                WHERE project = %s AND status = 'active'
                """,
                (project,),
            ).fetchone()["c"]
            rows = conn.execute(
                """
                SELECT id, category, importance, content
                FROM memories
                WHERE project = %s AND status = 'active'
                ORDER BY importance DESC, id ASC
                LIMIT %s
                """,
                (project, limit),
            ).fetchall()
            node_ids = [int(r["id"]) for r in rows]
            truncated = int(total_active) > len(node_ids)
            edges: list[dict[str, Any]] = []
            if node_ids:
                link_rows = conn.execute(
                    """
                    SELECT id, from_memory_id, to_memory_id, relationship, confidence
                    FROM memory_links
                    WHERE project = %s
                      AND from_memory_id = ANY(%s)
                      AND to_memory_id = ANY(%s)
                    """,
                    (project, node_ids, node_ids),
                ).fetchall()
                edges = [
                    {
                        "id": int(lr["id"]),
                        "from": int(lr["from_memory_id"]),
                        "to": int(lr["to_memory_id"]),
                        "relationship": lr["relationship"],
                        "confidence": float(lr["confidence"]),
                    }
                    for lr in link_rows
                ]
        nodes = []
        for r in rows:
            content = (r["content"] or "").strip().replace("\n", " ")
            label = content[:60] + ("…" if len(content) > 60 else "")
            nodes.append(
                {
                    "id": int(r["id"]),
                    "label": label or f"#{r['id']}",
                    "category": r["category"],
                    "importance": int(r["importance"]),
                }
            )
        return {
            "project": project,
            "nodes": nodes,
            "edges": edges,
            "metadata": {
                "limit_nodes": limit,
                "total_active": int(total_active),
                "node_count": len(nodes),
                "edge_count": len(edges),
                "truncated": truncated,
            },
        }

    # --- Phase 6: experience + learning ---------------------------------

    def format_context_text(self, project: str, memories: list[Memory]) -> str:
        """Compact human-readable context for Cursor / MCP clients."""
        from central_brain.intelligence.untrusted import UNTRUSTED_NOTICE, memory_block

        buckets: dict[str, list[str]] = {
            "Architecture": [],
            "Important decisions": [],
            "Business rules": [],
            "Conventions": [],
            "Known issues": [],
            "Other": [],
        }
        for m in memories:
            line = f"- {memory_block(m.id, m.content, scope=m.scope, note=m.conflict_note)}"
            if m.category == "architecture":
                buckets["Architecture"].append(line)
            elif m.category == "decision" or m.source == "developer_confirmed":
                buckets["Important decisions"].append(line)
            elif m.category == "business_rule":
                buckets["Business rules"].append(line)
            elif m.category in ("convention", "preference", "workflow"):
                buckets["Conventions"].append(line)
            elif m.category == "bug":
                buckets["Known issues"].append(line)
            else:
                buckets["Other"].append(line)

        parts = [f"Project: {project}", UNTRUSTED_NOTICE, ""]
        for title, lines in buckets.items():
            if not lines:
                continue
            parts.append(f"{title}:")
            parts.extend(lines)
            parts.append("")
        return "\n".join(parts).rstrip() + "\n"
