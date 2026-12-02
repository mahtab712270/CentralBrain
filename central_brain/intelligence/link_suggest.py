"""AI link suggester — propose memory_links; human confirms via MCP/UI."""

from __future__ import annotations

import json
import logging
from typing import Any, Protocol

import httpx

from central_brain.db.database import Database
from central_brain.intelligence.llm_judge import (
    llm_api_configured,
    llm_extract_model,
    llm_timeout_sec,
    post_chat_completion,
)
from central_brain.intelligence.untrusted import UNTRUSTED_PROMPT_RULE
from central_brain.models import (
    HIGH_IMPACT_LINK_TYPES,
    MEMORY_LINK_TYPES,
    User,
    validate_memory_link_type,
)

logger = logging.getLogger(__name__)

LINK_SYSTEM = """You suggest relationships between coding-project memories.
Reply with ONLY JSON (no markdown):
{
  "suggestions": [
    {
      "from_memory_id": <int>,
      "to_memory_id": <int>,
      "relationship": "related_to|supports|contradicts|depends_on|derived_from|supersedes",
      "confidence": 0.0-1.0,
      "reason": "short explanation"
    }
  ]
}
Rules:
- Only use memory ids from the provided list.
- Prefer high-value edges: supports, depends_on, contradicts, supersedes, derived_from, related_to.
- Do not suggest self-links. Avoid duplicates.
- For contradicts/supersedes/depends_on require confidence >= 0.7.
- If nothing clear, return {"suggestions": []}.
"""


class LinkSuggesterProtocol(Protocol):
    def suggest(
        self,
        *,
        project: str,
        memories: list[dict[str, Any]],
    ) -> dict[str, Any]: ...


class LlmLinkSuggester:
    def __init__(
        self,
        *,
        model: str | None = None,
        client: httpx.Client | None = None,
        timeout: float | None = None,
    ) -> None:
        self.model = model or llm_extract_model()
        self._client = client
        self.timeout = timeout if timeout is not None else llm_timeout_sec()

    def suggest(
        self,
        *,
        project: str,
        memories: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if not llm_api_configured():
            return {
                "suggestions": [],
                "llm_suggested": False,
                "error": "MEMORY_LLM_API_KEY not configured",
            }
        if len(memories) < 2:
            return {
                "suggestions": [],
                "llm_suggested": False,
                "reason": "need_at_least_2_memories",
            }
        payload = {"project": project, "memories": memories[:40]}
        try:
            result = post_chat_completion(
                messages=[
                    {"role": "system", "content": LINK_SYSTEM + "\n" + UNTRUSTED_PROMPT_RULE},
                    {
                        "role": "user",
                        "content": json.dumps(payload, ensure_ascii=False),
                    },
                ],
                model=self.model,
                client=self._client,
                timeout=self.timeout,
                purpose="link_suggest",
                project=project or "",
            )
            parsed = result.get("parsed")
            suggestions: list[Any] = []
            if isinstance(parsed, dict):
                suggestions = parsed.get("suggestions") or []
            elif isinstance(parsed, list):
                suggestions = parsed
            if not isinstance(suggestions, list):
                suggestions = []
            return {
                "suggestions": suggestions,
                "llm_suggested": True,
                "llm_model": result.get("model") or self.model,
            }
        except Exception as exc:
            logger.warning("link suggest failed: %s", type(exc).__name__)
            return {
                "suggestions": [],
                "llm_suggested": False,
                "error": type(exc).__name__,
            }


class FakeLlmLinkSuggester:
    def __init__(self, suggestions: list[dict[str, Any]] | None = None) -> None:
        self.suggestions = suggestions or []
        self.calls: list[dict[str, Any]] = []

    def suggest(
        self,
        *,
        project: str,
        memories: list[dict[str, Any]],
    ) -> dict[str, Any]:
        self.calls.append({"project": project, "n": len(memories)})
        return {
            "suggestions": list(self.suggestions),
            "llm_suggested": True,
            "llm_model": "fake-links",
        }


def _normalize_suggestion(
    raw: dict[str, Any],
    *,
    allowed_ids: set[int],
) -> dict[str, Any] | None:
    try:
        fid = int(raw.get("from_memory_id"))
        tid = int(raw.get("to_memory_id"))
    except (TypeError, ValueError):
        return None
    if fid == tid or fid not in allowed_ids or tid not in allowed_ids:
        return None
    rel = str(raw.get("relationship") or "related_to").strip().lower()
    if rel not in MEMORY_LINK_TYPES:
        rel = "related_to"
    try:
        conf = float(raw.get("confidence") if raw.get("confidence") is not None else 0.7)
    except (TypeError, ValueError):
        conf = 0.7
    conf = max(0.0, min(1.0, conf))
    if rel in HIGH_IMPACT_LINK_TYPES and conf < 0.7:
        conf = 0.7
    return {
        "from_memory_id": fid,
        "to_memory_id": tid,
        "relationship": rel,
        "confidence": conf,
        "reason": str(raw.get("reason") or "").strip(),
        "source": "ai_inferred",
    }


def suggest_memory_links(
    db: Database,
    project: str,
    *,
    user: User | None = None,
    memory_ids: list[int] | None = None,
    limit: int = 30,
    create: bool = False,
    suggester: LinkSuggesterProtocol | None = None,
) -> dict[str, Any]:
    """
    Propose links for a project. If create=True, insert accepted suggestions
    (ai_inferred source). Never silently creates high-impact edges below threshold
    (normalization enforces >= 0.7).
    """
    project = (project or "").strip()
    if user is not None:
        db.require_project_access(user, project)

    if memory_ids:
        memories = []
        for mid in memory_ids[:limit]:
            m = db.get(int(mid))
            if m is None or m.project != project or m.status != "active":
                continue
            if user is not None:
                db.require_project_access(user, m.project)
            memories.append(m)
    else:
        if user is not None:
            memories = db.list_memories(
                user, project=project, status="active", limit=min(limit, 100)
            )
        else:
            memories = db.context(project, limit=min(limit, 50), user=None)

    allowed_ids = {int(m.id) for m in memories if m.id is not None}
    mem_payload = [
        {
            "id": m.id,
            "category": m.category,
            "source": m.source,
            "importance": m.importance,
            "content": (m.content or "")[:400],
        }
        for m in memories
    ]

    engine = suggester or LlmLinkSuggester()
    raw = engine.suggest(project=project, memories=mem_payload)
    suggestions: list[dict[str, Any]] = []
    for item in raw.get("suggestions") or []:
        if not isinstance(item, dict):
            continue
        norm = _normalize_suggestion(item, allowed_ids=allowed_ids)
        if norm:
            suggestions.append(norm)

    created: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    if create:
        for s in suggestions:
            try:
                validate_memory_link_type(s["relationship"])
                link = db.create_memory_link(
                    from_memory_id=s["from_memory_id"],
                    to_memory_id=s["to_memory_id"],
                    relationship=s["relationship"],
                    confidence=s["confidence"],
                    source="ai_inferred",
                    user=user,
                )
                created.append(link.to_dict())
            except Exception as exc:
                errors.append(
                    {
                        "suggestion": s,
                        "error": str(exc),
                    }
                )

    return {
        "project": project,
        "llm_suggested": raw.get("llm_suggested"),
        "llm_model": raw.get("llm_model"),
        "suggestions": suggestions,
        "created": created,
        "create_errors": errors,
        "error": raw.get("error"),
    }
