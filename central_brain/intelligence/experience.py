"""Phase 6 experience events — learning signals, not knowledge."""

from __future__ import annotations

import json
from typing import Any

from central_brain.db.database import Database
from central_brain.models import (
    ExperienceEvent,
    User,
    ValidationError,
    contains_secrets,
    validate_experience_event_type,
    validate_experience_source,
    validate_project,
)

# Compact metadata only
_MAX_META_KEYS = 12
_MAX_META_VALUE_LEN = 200
_MAX_META_JSON_BYTES = 2048
_BLOCKED_META_KEYS = frozenset(
    {
        "conversation",
        "transcript",
        "password",
        "token",
        "api_key",
        "secret",
        "authorization",
        "chain_of_thought",
        "cot",
        "raw_prompt",
    }
)


def sanitize_experience_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Keep metadata compact and free of secrets / conversation dumps."""
    if not metadata:
        return {}
    out: dict[str, Any] = {}
    for i, (key, value) in enumerate(metadata.items()):
        if i >= _MAX_META_KEYS:
            break
        k = str(key).strip().lower()[:64]
        if not k or k in _BLOCKED_META_KEYS:
            continue
        if isinstance(value, (bool, int, float)):
            out[k] = value
            continue
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            # ids / short tags only
            cleaned: list[Any] = []
            for item in list(value)[:20]:
                if isinstance(item, (bool, int, float)):
                    cleaned.append(item)
                else:
                    s = str(item).strip()[:80]
                    if s and not contains_secrets(s):
                        cleaned.append(s)
            out[k] = cleaned
            continue
        text = str(value).strip()
        if len(text) > _MAX_META_VALUE_LEN:
            text = text[:_MAX_META_VALUE_LEN]
        if contains_secrets(text):
            raise ValidationError(
                "Refusing to store experience metadata that looks like a secret"
            )
        # Reject large free-form blobs that look like conversation
        if "\n" in text and len(text) > 120:
            raise ValidationError(
                "Experience metadata must not contain conversation transcripts"
            )
        out[k] = text
    raw = json.dumps(out, separators=(",", ":"))
    if len(raw.encode("utf-8")) > _MAX_META_JSON_BYTES:
        raise ValidationError("Experience metadata too large")
    return out


def record_experience(
    db: Database,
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
    """Validate and persist a compact experience event."""
    project = validate_project(project)
    event_type = validate_experience_event_type(event_type)
    source = validate_experience_source(source)
    return db.record_experience_event(
        project=project,
        event_type=event_type,
        source=source,
        memory_id=memory_id,
        link_id=link_id,
        session_id=session_id,
        confidence=confidence,
        metadata=metadata,
        user=user,
    )


def record_experience_for_memories(
    db: Database,
    *,
    project: str,
    event_type: str,
    memory_ids: list[int],
    source: str = "implicit",
    session_id: str | None = None,
    confidence: float = 1.0,
    metadata: dict[str, Any] | None = None,
    user: User | None = None,
) -> list[ExperienceEvent]:
    events: list[ExperienceEvent] = []
    for mid in memory_ids:
        if not mid:
            continue
        events.append(
            record_experience(
                db,
                project=project,
                event_type=event_type,
                source=source,
                memory_id=int(mid),
                session_id=session_id,
                confidence=confidence,
                metadata=metadata,
                user=user,
            )
        )
    return events
