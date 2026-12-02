"""Learning and experience repository methods mixed into the Database facade."""

from __future__ import annotations

from typing import Any

from central_brain.db.util import utc_now
from central_brain.models import (
    ExperienceEvent,
    LearningPolicy,
    LearningProposal,
    MemoryLearningProfile,
    User,
    ValidationError,
    validate_experience_event_type,
    validate_experience_source,
    validate_learning_proposal_status,
    validate_learning_proposal_type,
    validate_learning_scope,
    validate_project,
)


class LearningMixin:
    def record_experience_event(
        self,
        *,
        project: str,
        event_type: str,
        source: str = "implicit",
        memory_id: int | None = None,
        link_id: int | None = None,
        session_id: str | None = None,
        confidence: float = 1.0,
        metadata: dict[str, Any] | None = None,
        user: User | None = None,
    ) -> ExperienceEvent:
        import json

        project = validate_project(project)
        event_type = validate_experience_event_type(event_type)
        source = validate_experience_source(source)
        conf = float(confidence)
        if conf < 0 or conf > 1:
            raise ValidationError("confidence must be between 0 and 1")
        if user is not None:
            self.require_project_access(user, project)
        meta = dict(metadata or {})
        # Compact metadata only — reject secrets / oversized blobs
        from central_brain.intelligence.experience import sanitize_experience_metadata

        meta = sanitize_experience_metadata(meta)
        now = utc_now()
        with self.connect() as conn:
            row = conn.execute(
                """
                INSERT INTO memory_experience_events (
                  project, session_id, memory_id, link_id, event_type, source,
                  confidence, metadata, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                RETURNING *
                """,
                (
                    project,
                    (session_id or "").strip() or None,
                    int(memory_id) if memory_id else None,
                    int(link_id) if link_id else None,
                    event_type,
                    source,
                    conf,
                    json.dumps(meta),
                    now,
                ),
            ).fetchone()
            conn.commit()
        return self._row_to_experience(row)

    def _row_to_experience(self, row: Any) -> ExperienceEvent:
        meta = row.get("metadata") or {}
        if isinstance(meta, str):
            import json

            try:
                meta = json.loads(meta)
            except json.JSONDecodeError:
                meta = {}
        return ExperienceEvent(
            id=int(row["id"]),
            project=row["project"],
            event_type=row["event_type"],
            source=row["source"],
            created_at=row["created_at"],
            session_id=row.get("session_id"),
            memory_id=row.get("memory_id"),
            link_id=row.get("link_id"),
            confidence=float(row.get("confidence") or 1.0),
            metadata=dict(meta) if meta else {},
        )

    def list_experience_events(
        self,
        project: str,
        *,
        event_type: str = "",
        memory_id: int | None = None,
        limit: int = 100,
        user: User | None = None,
    ) -> list[ExperienceEvent]:
        project = validate_project(project)
        if user is not None:
            self.require_project_access(user, project)
        limit = max(1, min(int(limit), 500))
        clauses = ["project = %s"]
        params: list[Any] = [project]
        if event_type.strip():
            clauses.append("event_type = %s")
            params.append(validate_experience_event_type(event_type))
        if memory_id is not None:
            clauses.append("memory_id = %s")
            params.append(int(memory_id))
        params.append(limit)
        sql = f"""
            SELECT * FROM memory_experience_events
            WHERE {" AND ".join(clauses)}
            ORDER BY created_at DESC, id DESC
            LIMIT %s
        """
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_experience(r) for r in rows]

    def count_experience_events(
        self,
        project: str,
        *,
        event_type: str = "",
        user: User | None = None,
    ) -> int:
        project = validate_project(project)
        if user is not None:
            self.require_project_access(user, project)
        clauses = ["project = %s"]
        params: list[Any] = [project]
        if event_type.strip():
            clauses.append("event_type = %s")
            params.append(validate_experience_event_type(event_type))
        with self.connect() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) AS c FROM memory_experience_events WHERE {' AND '.join(clauses)}",
                params,
            ).fetchone()
        return int(row["c"])

    def upsert_learning_profile(
        self,
        profile: MemoryLearningProfile,
        *,
        user: User | None = None,
    ) -> MemoryLearningProfile:
        if user is not None:
            self.require_project_access(user, profile.project)
        now = utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO memory_learning_profiles (
                  memory_id, project, retrieval_frequency, usefulness_rate,
                  rejection_rate, confirmation_rate, correction_rate, conflict_rate,
                  freshness_signal, reasoning_support_rate, evidence_score, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (memory_id) DO UPDATE SET
                  project = EXCLUDED.project,
                  retrieval_frequency = EXCLUDED.retrieval_frequency,
                  usefulness_rate = EXCLUDED.usefulness_rate,
                  rejection_rate = EXCLUDED.rejection_rate,
                  confirmation_rate = EXCLUDED.confirmation_rate,
                  correction_rate = EXCLUDED.correction_rate,
                  conflict_rate = EXCLUDED.conflict_rate,
                  freshness_signal = EXCLUDED.freshness_signal,
                  reasoning_support_rate = EXCLUDED.reasoning_support_rate,
                  evidence_score = EXCLUDED.evidence_score,
                  updated_at = EXCLUDED.updated_at
                """,
                (
                    profile.memory_id,
                    profile.project,
                    int(profile.retrieval_frequency),
                    float(profile.usefulness_rate),
                    float(profile.rejection_rate),
                    float(profile.confirmation_rate),
                    float(profile.correction_rate),
                    float(profile.conflict_rate),
                    float(profile.freshness_signal),
                    float(profile.reasoning_support_rate),
                    float(profile.evidence_score),
                    now,
                ),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM memory_learning_profiles WHERE memory_id = %s",
                (profile.memory_id,),
            ).fetchone()
        return self._row_to_learning_profile(row)

    def _row_to_learning_profile(self, row: Any) -> MemoryLearningProfile:
        return MemoryLearningProfile(
            memory_id=int(row["memory_id"]),
            project=row["project"],
            retrieval_frequency=int(row.get("retrieval_frequency") or 0),
            usefulness_rate=float(row.get("usefulness_rate") or 0),
            rejection_rate=float(row.get("rejection_rate") or 0),
            confirmation_rate=float(row.get("confirmation_rate") or 0),
            correction_rate=float(row.get("correction_rate") or 0),
            conflict_rate=float(row.get("conflict_rate") or 0),
            freshness_signal=float(row.get("freshness_signal") or 0.5),
            reasoning_support_rate=float(row.get("reasoning_support_rate") or 0),
            evidence_score=float(row.get("evidence_score") or 0.5),
            updated_at=row.get("updated_at") or "",
            quality=(
                float(row["quality"]) if row.get("quality") is not None else None
            ),
        )

    def set_profile_quality(
        self,
        memory_id: int,
        project: str,
        *,
        quality: float,
        freshness: float,
        evidence: float,
    ) -> None:
        """Upsert quality/freshness/evidence without touching feedback-driven rates."""
        now = utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO memory_learning_profiles (
                  memory_id, project, freshness_signal, evidence_score, quality, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (memory_id) DO UPDATE SET
                  project = EXCLUDED.project,
                  freshness_signal = EXCLUDED.freshness_signal,
                  evidence_score = EXCLUDED.evidence_score,
                  quality = EXCLUDED.quality,
                  updated_at = EXCLUDED.updated_at
                """,
                (int(memory_id), project, float(freshness), float(evidence), float(quality), now),
            )
            conn.commit()

    def get_learning_profile(
        self, memory_id: int, *, user: User | None = None
    ) -> MemoryLearningProfile | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM memory_learning_profiles WHERE memory_id = %s",
                (int(memory_id),),
            ).fetchone()
        if row is None:
            return None
        if user is not None:
            self.require_project_access(user, row["project"])
        return self._row_to_learning_profile(row)

    def list_learning_profiles(
        self, project: str, *, limit: int = 50, user: User | None = None
    ) -> list[MemoryLearningProfile]:
        project = validate_project(project)
        if user is not None:
            self.require_project_access(user, project)
        limit = max(1, min(int(limit), 200))
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM memory_learning_profiles
                WHERE project = %s
                ORDER BY evidence_score DESC, memory_id
                LIMIT %s
                """,
                (project, limit),
            ).fetchall()
        return [self._row_to_learning_profile(r) for r in rows]

    def create_learning_proposal(
        self,
        *,
        project: str,
        proposal_type: str,
        target: str,
        current_value: dict[str, Any],
        proposed_value: dict[str, Any],
        evidence_count: int,
        confidence: float,
        scope: str = "project",
        metrics: dict[str, Any] | None = None,
        user: User | None = None,
    ) -> LearningProposal:
        import json

        project = validate_project(project)
        proposal_type = validate_learning_proposal_type(proposal_type)
        scope = validate_learning_scope(scope)
        if scope == "global" and proposal_type not in (
            "ranking_adjustment",
            "retrieval_policy",
            "context_adjustment",
        ):
            raise ValidationError(
                "Global scope only allows ranking/retrieval/context meta policies"
            )
        # Never allow content mutation proposals
        if "content" in (proposed_value or {}) or target.startswith("memory_content:"):
            raise ValidationError(
                "Learning proposals cannot mutate memory content"
            )
        if user is not None and scope == "project":
            self.require_project_access(user, project)
        now = utc_now()
        with self.connect() as conn:
            # Deduplicate pending same target+type
            existing = conn.execute(
                """
                SELECT * FROM memory_learning_proposals
                WHERE project = %s AND proposal_type = %s AND target = %s
                  AND status = 'pending'
                ORDER BY id DESC LIMIT 1
                """,
                (project, proposal_type, target),
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE memory_learning_proposals SET
                      current_value = %s::jsonb,
                      proposed_value = %s::jsonb,
                      evidence_count = %s,
                      confidence = %s,
                      metrics = %s::jsonb
                    WHERE id = %s
                    """,
                    (
                        json.dumps(current_value or {}),
                        json.dumps(proposed_value or {}),
                        int(evidence_count),
                        float(confidence),
                        json.dumps(metrics or {}),
                        existing["id"],
                    ),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM memory_learning_proposals WHERE id = %s",
                    (existing["id"],),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    INSERT INTO memory_learning_proposals (
                      project, scope, proposal_type, target, current_value,
                      proposed_value, evidence_count, confidence, metrics,
                      status, created_at
                    ) VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s::jsonb, 'pending', %s)
                    RETURNING *
                    """,
                    (
                        project,
                        scope,
                        proposal_type,
                        target.strip(),
                        json.dumps(current_value or {}),
                        json.dumps(proposed_value or {}),
                        int(evidence_count),
                        float(confidence),
                        json.dumps(metrics or {}),
                        now,
                    ),
                ).fetchone()
                conn.commit()
        return self._row_to_learning_proposal(row)

    def _row_to_learning_proposal(self, row: Any) -> LearningProposal:
        def _j(val: Any) -> dict[str, Any]:
            if val is None:
                return {}
            if isinstance(val, dict):
                return dict(val)
            import json

            try:
                return dict(json.loads(val))
            except (json.JSONDecodeError, TypeError):
                return {}

        return LearningProposal(
            id=int(row["id"]),
            project=row["project"],
            scope=row["scope"],
            proposal_type=row["proposal_type"],
            target=row["target"],
            current_value=_j(row.get("current_value")),
            proposed_value=_j(row.get("proposed_value")),
            evidence_count=int(row.get("evidence_count") or 0),
            confidence=float(row.get("confidence") or 0),
            status=row["status"],
            created_at=row["created_at"],
            metrics=_j(row.get("metrics")),
            reviewed_at=row.get("reviewed_at"),
            reviewed_by=row.get("reviewed_by"),
        )

    def get_learning_proposal(
        self, proposal_id: int, *, user: User | None = None
    ) -> LearningProposal | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM memory_learning_proposals WHERE id = %s",
                (int(proposal_id),),
            ).fetchone()
        if row is None:
            return None
        if user is not None and row["scope"] == "project":
            self.require_project_access(user, row["project"])
        return self._row_to_learning_proposal(row)

    def list_learning_proposals(
        self,
        project: str,
        *,
        status: str = "",
        limit: int = 50,
        user: User | None = None,
    ) -> list[LearningProposal]:
        project = validate_project(project)
        if user is not None:
            self.require_project_access(user, project)
        limit = max(1, min(int(limit), 200))
        clauses = ["project = %s"]
        params: list[Any] = [project]
        if status.strip():
            clauses.append("status = %s")
            params.append(validate_learning_proposal_status(status))
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM memory_learning_proposals
                WHERE {" AND ".join(clauses)}
                ORDER BY created_at DESC, id DESC
                LIMIT %s
                """,
                params,
            ).fetchall()
        return [self._row_to_learning_proposal(r) for r in rows]

    def set_learning_proposal_metrics(self, proposal_id: int, metrics: dict[str, Any]) -> None:
        """Phase 13.5: attach the eval replay (metrics JSON only; never the proposal itself)."""
        import json

        with self.connect() as conn:
            conn.execute("UPDATE memory_learning_proposals SET metrics = %s::jsonb WHERE id = %s",
                         (json.dumps(metrics, default=str), int(proposal_id)))
            conn.commit()

    def update_learning_proposal_status(
        self,
        proposal_id: int,
        *,
        status: str,
        reviewed_by: int | None = None,
        user: User | None = None,
    ) -> LearningProposal:
        status = validate_learning_proposal_status(status)
        prop = self.get_learning_proposal(proposal_id, user=user)
        if prop is None:
            raise KeyError(f"Proposal {proposal_id} not found")
        now = utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE memory_learning_proposals
                SET status = %s, reviewed_at = %s, reviewed_by = %s
                WHERE id = %s
                """,
                (status, now, reviewed_by, int(proposal_id)),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM memory_learning_proposals WHERE id = %s",
                (int(proposal_id),),
            ).fetchone()
        return self._row_to_learning_proposal(row)

    def upsert_learning_policy(
        self,
        *,
        project: str,
        policy_type: str,
        payload: dict[str, Any],
        scope: str = "project",
        proposal_id: int | None = None,
        user: User | None = None,
    ) -> LearningPolicy:
        import json

        project = validate_project(project)
        scope = validate_learning_scope(scope)
        if user is not None and scope == "project":
            self.require_project_access(user, project)
        now = utc_now()
        # Deactivate prior same type
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE memory_learning_policies
                SET active = FALSE
                WHERE project = %s AND scope = %s AND policy_type = %s AND active = TRUE
                """,
                (project, scope, policy_type),
            )
            row = conn.execute(
                """
                INSERT INTO memory_learning_policies (
                  project, scope, policy_type, payload, proposal_id, active, activated_at
                ) VALUES (%s, %s, %s, %s::jsonb, %s, TRUE, %s)
                ON CONFLICT (project, scope, policy_type) DO UPDATE SET
                  payload = EXCLUDED.payload,
                  proposal_id = EXCLUDED.proposal_id,
                  active = TRUE,
                  activated_at = EXCLUDED.activated_at
                RETURNING *
                """,
                (
                    project,
                    scope,
                    policy_type,
                    json.dumps(payload or {}),
                    int(proposal_id) if proposal_id else None,
                    now,
                ),
            ).fetchone()
            conn.commit()
        return self._row_to_learning_policy(row)

    def _row_to_learning_policy(self, row: Any) -> LearningPolicy:
        payload = row.get("payload") or {}
        if isinstance(payload, str):
            import json

            try:
                payload = json.loads(payload)
            except json.JSONDecodeError:
                payload = {}
        return LearningPolicy(
            id=int(row["id"]),
            project=row["project"],
            scope=row["scope"],
            policy_type=row["policy_type"],
            payload=dict(payload) if payload else {},
            active=bool(row.get("active")),
            activated_at=row["activated_at"],
            proposal_id=row.get("proposal_id"),
        )

    def get_active_learning_policy(
        self,
        project: str,
        policy_type: str,
        *,
        user: User | None = None,
    ) -> LearningPolicy | None:
        project = validate_project(project)
        if user is not None:
            self.require_project_access(user, project)
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM memory_learning_policies
                WHERE project = %s AND policy_type = %s AND active = TRUE
                  AND scope = 'project'
                ORDER BY activated_at DESC LIMIT 1
                """,
                (project, policy_type),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_learning_policy(row)

    def list_active_learning_policies(
        self, project: str, *, user: User | None = None
    ) -> list[LearningPolicy]:
        project = validate_project(project)
        if user is not None:
            self.require_project_access(user, project)
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM memory_learning_policies
                WHERE project = %s AND active = TRUE
                ORDER BY policy_type
                """,
                (project,),
            ).fetchall()
        return [self._row_to_learning_policy(r) for r in rows]

    def learning_status_counts(
        self, project: str, *, user: User | None = None
    ) -> dict[str, Any]:
        project = validate_project(project)
        if user is not None:
            self.require_project_access(user, project)
        with self.connect() as conn:
            total = conn.execute(
                "SELECT COUNT(*) AS c FROM memory_experience_events WHERE project = %s",
                (project,),
            ).fetchone()["c"]
            by_type = conn.execute(
                """
                SELECT event_type, COUNT(*) AS c FROM memory_experience_events
                WHERE project = %s GROUP BY event_type
                """,
                (project,),
            ).fetchall()
            pending = conn.execute(
                """
                SELECT COUNT(*) AS c FROM memory_learning_proposals
                WHERE project = %s AND status = 'pending'
                """,
                (project,),
            ).fetchone()["c"]
            approved = conn.execute(
                """
                SELECT COUNT(*) AS c FROM memory_learning_proposals
                WHERE project = %s AND status IN ('approved', 'applied')
                """,
                (project,),
            ).fetchone()["c"]
            rejected = conn.execute(
                """
                SELECT COUNT(*) AS c FROM memory_learning_proposals
                WHERE project = %s AND status = 'rejected'
                """,
                (project,),
            ).fetchone()["c"]
            active_pol = conn.execute(
                """
                SELECT COUNT(*) AS c FROM memory_learning_policies
                WHERE project = %s AND active = TRUE
                """,
                (project,),
            ).fetchone()["c"]
        type_counts = {r["event_type"]: int(r["c"]) for r in by_type}
        useful = type_counts.get("feedback_useful", 0) + type_counts.get(
            "memory_confirmed", 0
        )
        rejected_fb = (
            type_counts.get("feedback_not_useful", 0)
            + type_counts.get("feedback_irrelevant", 0)
            + type_counts.get("memory_rejected", 0)
        )
        labeled = useful + rejected_fb
        useful_rate = (useful / labeled) if labeled else None
        grounded_ok = type_counts.get("reasoning_success", 0)
        grounded_fail = type_counts.get("reasoning_failure", 0)
        grounded_total = grounded_ok + grounded_fail
        return {
            "project": project,
            "experience_events": int(total),
            "events_by_type": type_counts,
            "useful_memory_rate": useful_rate,
            "grounded_answer_rate": (
                grounded_ok / grounded_total if grounded_total else None
            ),
            "pending_proposals": int(pending),
            "proposals_approved": int(approved),
            "proposals_rejected": int(rejected),
            "active_adaptations": int(active_pol),
        }
