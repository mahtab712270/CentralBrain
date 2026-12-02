"""Phase 6 explicit memory feedback + correction → Phase 3 drafts."""

from __future__ import annotations

from typing import Any

from central_brain.db.database import Database
from central_brain.intelligence.experience import record_experience
from central_brain.intelligence.memory import MemoryIntelligence
from central_brain.models import (
    MemoryCandidate,
    User,
    ValidationError,
    contains_secrets,
    validate_memory_feedback,
)

_FEEDBACK_TO_EVENT = {
    "useful": "feedback_useful",
    "not_useful": "feedback_not_useful",
    "incorrect": "feedback_incorrect",
    "outdated": "feedback_outdated",
    "irrelevant": "feedback_irrelevant",
}


def apply_memory_feedback(
    db: Database,
    *,
    memory_id: int,
    feedback: str,
    reason: str = "",
    user: User | None = None,
    correction_content: str = "",
) -> dict[str, Any]:
    """
    Record explicit feedback. Never mutates memory content.
    incorrect/outdated may create a Phase 3 REVIEW/SUPERSEDE draft when
    correction_content (or reason) provides a candidate fact.
    """
    feedback = validate_memory_feedback(feedback)
    mem = db.get(int(memory_id))
    if mem is None:
        raise KeyError(f"Memory {memory_id} not found")
    if user is not None:
        db.require_project_access(user, mem.project)

    reason_text = (reason or "").strip()
    if reason_text and contains_secrets(reason_text):
        raise ValidationError(
            "Refusing feedback reason that looks like a secret"
        )
    if len(reason_text) > 500:
        raise ValidationError("Feedback reason too long (max 500 chars)")

    event_type = _FEEDBACK_TO_EVENT[feedback]
    meta: dict[str, Any] = {"feedback": feedback}
    if reason_text:
        meta["reason"] = reason_text[:200]

    event = record_experience(
        db,
        project=mem.project,
        event_type=event_type,
        source="explicit",
        memory_id=mem.id,
        confidence=1.0,
        metadata=meta,
        user=user,
    )

    # Usage counters (also emits implicit twin — disable twin to avoid double)
    if feedback == "useful":
        db.record_memory_usage(
            [mem.id], event="useful", user=user, emit_experience=False
        )
    elif feedback in ("not_useful", "irrelevant", "incorrect", "outdated"):
        db.record_memory_usage(
            [mem.id], event="dismissed", user=user, emit_experience=False
        )

    result: dict[str, Any] = {
        "memory_id": mem.id,
        "project": mem.project,
        "feedback": feedback,
        "event": event.to_dict(),
        "content_mutated": False,
        "draft": None,
    }

    if feedback in ("incorrect", "outdated"):
        candidate_text = (correction_content or "").strip() or reason_text
        if candidate_text:
            if contains_secrets(candidate_text):
                raise ValidationError(
                    "Refusing correction content that looks like a secret"
                )
            # Correction → Phase 3 analyzer → draft (never live write)
            cand = MemoryCandidate(
                content=candidate_text,
                project=mem.project,
                category=mem.category,
                importance=mem.importance,
                source="conversation",
                reason=f"User feedback ({feedback}) on memory {mem.id}",
                existing_memory_id=mem.id,
            )
            intel = MemoryIntelligence(db)
            decision = intel.propose(cand, user=user)
            result["draft"] = {
                "draft_id": decision.draft_id,
                "action": decision.action,
                "reason": decision.reason,
                "confidence": decision.confidence,
            }
            record_experience(
                db,
                project=mem.project,
                event_type="answer_corrected",
                source="explicit",
                memory_id=mem.id,
                metadata={"feedback": feedback, "draft_id": decision.draft_id},
                user=user,
            )
        else:
            # Mark stale signal without content rewrite
            record_experience(
                db,
                project=mem.project,
                event_type="memory_marked_stale",
                source="explicit",
                memory_id=mem.id,
                metadata={"feedback": feedback},
                user=user,
            )

    return result
