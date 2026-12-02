"""AI curator: conflict supersede/UPDATE writer + stale-memory auditor (draft-gated)."""

from __future__ import annotations

import json
import logging
from typing import Any, Protocol

import httpx

from central_brain.db.database import Database
from central_brain.intelligence.evaluation import MemoryEvaluator
from central_brain.intelligence.llm_judge import (
    llm_api_configured,
    llm_extract_model,
    llm_judge_model,
    llm_timeout_sec,
    post_chat_completion,
)
from central_brain.intelligence.untrusted import UNTRUSTED_PROMPT_RULE
from central_brain.models import (
    MemoryCandidate,
    User,
    confidence_for_source,
    normalize_memory_content,
)

logger = logging.getLogger(__name__)

CURATE_SYSTEM = """You draft a replacement CentralBrain fact after a conflict or update.
Reply with ONLY JSON (no markdown):
{
  "action": "UPDATE" | "SUPERSEDE",
  "content": "short durable factual sentence (the new memory text)",
  "existing_memory_id": <int from related list>,
  "category": "architecture|decision|convention|database|api|bug|business_rule|infrastructure|preference|workflow",
  "importance": 1-5,
  "confidence": 0.0-1.0,
  "reason": "why this UPDATE or SUPERSEDE"
}
Rules:
- UPDATE: same fact, clearer/richer wording.
- SUPERSEDE: fact changed (versions, migrations, replacements).
- Only use existing_memory_id from the provided related memories.
- Never invent ids. Never include secrets.
- Keep content one short factual sentence suitable as long-term project memory.
"""

CURATE_SYSTEM += "\n" + UNTRUSTED_PROMPT_RULE + "\n"

AUDIT_SYSTEM = """You audit stale or conflicting coding memories for maintenance.
Reply with ONLY JSON (no markdown):
{
  "proposals": [
    {
      "action": "UPDATE" | "SUPERSEDE" | "REVIEW",
      "memory_id": <int>,
      "content": "proposed new text (required for UPDATE/SUPERSEDE; copy improved wording)",
      "category": "optional category",
      "importance": 1-5,
      "confidence": 0.0-1.0,
      "reason": "why this maintenance action"
    }
  ]
}
Rules:
- Prefer REVIEW when unsure or when source is developer_confirmed and evidence is weak.
- SUPERSEDE only when the fact clearly changed vs neighbors.
- UPDATE for clearer wording of the same fact.
- Only use memory ids from the provided list. Do not invent facts beyond the texts given.
- If nothing needs change, return {"proposals": []}.
"""

AUDIT_SYSTEM += "\n" + UNTRUSTED_PROMPT_RULE + "\n"


class CuratorProtocol(Protocol):
    def draft_change(
        self,
        *,
        candidate: dict[str, Any],
        related: list[dict[str, Any]],
        preferred_action: str = "",
    ) -> dict[str, Any]: ...


class AuditorProtocol(Protocol):
    def audit(
        self,
        *,
        project: str,
        memories: list[dict[str, Any]],
        evaluations: list[dict[str, Any]],
    ) -> dict[str, Any]: ...


class LlmCurator:
    """Draft UPDATE/SUPERSEDE replacement text via LLM."""

    def __init__(
        self,
        *,
        model: str | None = None,
        client: httpx.Client | None = None,
        timeout: float | None = None,
    ) -> None:
        self.model = model or llm_judge_model()
        self._client = client
        self.timeout = timeout if timeout is not None else llm_timeout_sec()

    def draft_change(
        self,
        *,
        candidate: dict[str, Any],
        related: list[dict[str, Any]],
        preferred_action: str = "",
    ) -> dict[str, Any]:
        if not llm_api_configured():
            return {
                "ok": False,
                "error": "MEMORY_LLM_API_KEY not configured",
                "llm_curated": False,
            }
        related_compact = [
            {
                "id": r.get("id"),
                "source": r.get("source"),
                "category": r.get("category"),
                "importance": r.get("importance"),
                "content": r.get("content") or r.get("snippet"),
            }
            for r in (related or [])[:12]
        ]
        payload = {
            "candidate": candidate,
            "related_memories": related_compact,
            "preferred_action": (preferred_action or "").upper() or None,
        }
        try:
            result = post_chat_completion(
                messages=[
                    {"role": "system", "content": CURATE_SYSTEM},
                    {
                        "role": "user",
                        "content": json.dumps(payload, ensure_ascii=False),
                    },
                ],
                model=self.model,
                client=self._client,
                timeout=self.timeout,
                purpose="curate",
                project=str(candidate.get("project") or ""),
            )
            parsed = result.get("parsed")
            if not isinstance(parsed, dict):
                return {"ok": False, "error": "non_object", "llm_curated": False}
            action = str(parsed.get("action") or preferred_action or "REVIEW").upper()
            if action not in ("UPDATE", "SUPERSEDE", "REVIEW"):
                action = "REVIEW"
            content = normalize_memory_content(str(parsed.get("content") or ""))
            eid = parsed.get("existing_memory_id")
            try:
                existing_id = (
                    int(eid)
                    if eid is not None and str(eid).strip() not in ("", "null", "None")
                    else None
                )
            except (TypeError, ValueError):
                existing_id = None
            return {
                "ok": True,
                "llm_curated": True,
                "llm_model": result.get("model") or self.model,
                "action": action,
                "content": content,
                "existing_memory_id": existing_id,
                "category": str(parsed.get("category") or candidate.get("category") or "decision"),
                "importance": int(parsed.get("importance") or candidate.get("importance") or 3),
                "confidence": float(
                    parsed.get("confidence")
                    if parsed.get("confidence") is not None
                    else candidate.get("confidence") or 0.7
                ),
                "reason": str(parsed.get("reason") or "LLM curated change").strip(),
            }
        except Exception as exc:
            logger.warning("LLM curator failed: %s", type(exc).__name__)
            return {
                "ok": False,
                "error": type(exc).__name__,
                "llm_curated": False,
            }


class LlmAuditor:
    """Batch stale/conflict review → maintenance proposals."""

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

    def audit(
        self,
        *,
        project: str,
        memories: list[dict[str, Any]],
        evaluations: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if not llm_api_configured():
            return {
                "proposals": [],
                "llm_audited": False,
                "error": "MEMORY_LLM_API_KEY not configured",
            }
        if not memories:
            return {"proposals": [], "llm_audited": False, "reason": "no_memories"}
        payload = {
            "project": project,
            "memories": memories[:40],
            "evaluations": evaluations[:40],
        }
        try:
            result = post_chat_completion(
                messages=[
                    {"role": "system", "content": AUDIT_SYSTEM},
                    {
                        "role": "user",
                        "content": json.dumps(payload, ensure_ascii=False),
                    },
                ],
                model=self.model,
                client=self._client,
                timeout=self.timeout,
                purpose="audit",
                project=project or "",
            )
            parsed = result.get("parsed")
            proposals: list[Any] = []
            if isinstance(parsed, dict):
                proposals = parsed.get("proposals") or []
            elif isinstance(parsed, list):
                proposals = parsed
            if not isinstance(proposals, list):
                proposals = []
            return {
                "proposals": proposals,
                "llm_audited": True,
                "llm_model": result.get("model") or self.model,
            }
        except Exception as exc:
            logger.warning("LLM auditor failed: %s", type(exc).__name__)
            return {
                "proposals": [],
                "llm_audited": False,
                "error": type(exc).__name__,
            }


class FakeLlmCurator:
    def __init__(self, response: dict[str, Any] | None = None) -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []

    def draft_change(
        self,
        *,
        candidate: dict[str, Any],
        related: list[dict[str, Any]],
        preferred_action: str = "",
    ) -> dict[str, Any]:
        self.calls.append(
            {"candidate": candidate, "related": related, "preferred": preferred_action}
        )
        if self.response is not None:
            out = dict(self.response)
            out.setdefault("ok", True)
            out.setdefault("llm_curated", True)
            return out
        eid = None
        if related:
            eid = related[0].get("id")
        return {
            "ok": True,
            "llm_curated": True,
            "llm_model": "fake-curator",
            "action": (preferred_action or "SUPERSEDE").upper(),
            "content": normalize_memory_content(
                str(candidate.get("content") or "Curated replacement fact.")
            ),
            "existing_memory_id": eid,
            "category": candidate.get("category") or "decision",
            "importance": int(candidate.get("importance") or 4),
            "confidence": 0.85,
            "reason": "fake curator",
        }


class FakeLlmAuditor:
    def __init__(self, proposals: list[dict[str, Any]] | None = None) -> None:
        self.proposals = proposals or []
        self.calls: list[dict[str, Any]] = []

    def audit(
        self,
        *,
        project: str,
        memories: list[dict[str, Any]],
        evaluations: list[dict[str, Any]],
    ) -> dict[str, Any]:
        self.calls.append(
            {"project": project, "n": len(memories), "evals": len(evaluations)}
        )
        return {
            "proposals": list(self.proposals),
            "llm_audited": True,
            "llm_model": "fake-auditor",
        }


def curate_conflict_draft(
    db: Database,
    *,
    candidate: MemoryCandidate | dict[str, Any],
    related: list[dict[str, Any]],
    preferred_action: str,
    user: User | None = None,
    curator: CuratorProtocol | None = None,
) -> dict[str, Any]:
    """
    LLM-draft an UPDATE/SUPERSEDE and persist as pending draft (never live-commits).
    """
    from central_brain.intelligence.memory import MemoryIntelligence

    if isinstance(candidate, MemoryCandidate):
        cand_dict = candidate.to_dict()
        cand_obj = candidate
    else:
        cand_dict = dict(candidate)
        cand_obj = MemoryCandidate(
            content=str(cand_dict.get("content") or ""),
            project=str(cand_dict.get("project") or ""),
            category=str(cand_dict.get("category") or "decision"),
            importance=int(cand_dict.get("importance") or 3),
            confidence=float(
                cand_dict.get("confidence")
                if cand_dict.get("confidence") is not None
                else confidence_for_source(str(cand_dict.get("source") or "ai_inferred"))
            ),
            source=str(cand_dict.get("source") or "ai_inferred"),
            reason=str(cand_dict.get("reason") or "ai curated"),
        )

    if user is not None:
        db.require_project_access(user, cand_obj.project)

    engine = curator or LlmCurator()
    curated = engine.draft_change(
        candidate=cand_dict,
        related=related,
        preferred_action=preferred_action,
    )
    if not curated.get("ok") or not curated.get("content"):
        return {
            "drafted": False,
            "error": curated.get("error") or "curation_failed",
            "curation": curated,
        }

    action = str(curated.get("action") or preferred_action or "REVIEW").upper()
    if action not in ("UPDATE", "SUPERSEDE"):
        # Still create REVIEW draft with proposed content for human
        action = "REVIEW"

    existing_id = curated.get("existing_memory_id")
    if existing_id is None and related:
        existing_id = related[0].get("id")

    refined = MemoryCandidate(
        content=str(curated["content"]),
        project=cand_obj.project,
        category=str(curated.get("category") or cand_obj.category),
        importance=int(curated.get("importance") or cand_obj.importance),
        confidence=float(curated.get("confidence") or cand_obj.confidence or 0.7),
        source=cand_obj.source,
        reason=str(curated.get("reason") or "ai curated"),
        existing_memory_id=int(existing_id) if existing_id is not None else None,
    )

    from central_brain.models import MemoryDecision

    decision = MemoryDecision(
        action=action,
        confidence=float(refined.confidence or 0.7),
        reason=str(curated.get("reason") or "AI curated change"),
        is_durable=True,
        is_duplicate=False,
        is_similar=True,
        is_conflicting=action == "SUPERSEDE",
        existing_memory_id=refined.existing_memory_id,
        candidate=refined.to_dict(),
        related_memories=related,
        llm_model=str(curated.get("llm_model") or ""),
        llm_judged=True,
    )
    intel = MemoryIntelligence(db)
    draft = intel._persist_draft(refined, decision, user, skip_curate=True)
    return {
        "drafted": True,
        "draft": draft.to_dict(),
        "curation": curated,
        "decision": decision.to_dict(),
    }


def audit_project_memories(
    db: Database,
    project: str,
    *,
    user: User | None = None,
    limit: int = 30,
    auditor: AuditorProtocol | None = None,
    persist_drafts: bool = True,
) -> dict[str, Any]:
    """
    Evaluate active memories; LLM proposes UPDATE/SUPERSEDE/REVIEW drafts.
    Never live-commits. developer_confirmed rows may still get REVIEW drafts.
    """
    from central_brain.intelligence.memory import MemoryIntelligence
    from central_brain.models import MemoryDecision

    project = (project or "").strip()
    if user is not None:
        db.require_project_access(user, project)

    memories = db.list_memories(user, project=project, status="active", limit=min(limit, 100)) if user else []
    if user is None:
        # Internal/test path without user — list via context
        memories = db.context(project, limit=min(limit, 50), user=None)

    # Focus on stale / conflict-flagged via evaluator
    evaluator = MemoryEvaluator(db)
    evals = evaluator.evaluate_many(memories, user=user)
    focus_ids: set[int] = set()
    eval_dicts: list[dict[str, Any]] = []
    for ev in evals:
        d = ev.to_dict()
        eval_dicts.append(d)
        if d.get("is_stale") or d.get("has_conflicts") or float(d.get("freshness") or 1) < 0.4:
            focus_ids.add(int(d["memory_id"]))

    # If nothing flagged, still send top-N lowest freshness for review
    if not focus_ids and eval_dicts:
        ranked = sorted(eval_dicts, key=lambda x: float(x.get("freshness") or 1.0))
        focus_ids = {int(x["memory_id"]) for x in ranked[: min(10, len(ranked))]}

    focus_mems = [m for m in memories if m.id in focus_ids] or list(memories)[:15]
    mem_payload = [
        {
            "id": m.id,
            "category": m.category,
            "importance": m.importance,
            "source": m.source,
            "content": m.content[:500],
            "updated_at": m.updated_at,
        }
        for m in focus_mems
    ]
    focus_eval = [e for e in eval_dicts if int(e.get("memory_id") or 0) in {m.id for m in focus_mems}]

    engine = auditor or LlmAuditor()
    result = engine.audit(
        project=project, memories=mem_payload, evaluations=focus_eval
    )
    proposals = result.get("proposals") or []
    drafts: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    if not persist_drafts:
        return {
            "project": project,
            "llm_audited": result.get("llm_audited"),
            "llm_model": result.get("llm_model"),
            "proposals": proposals,
            "drafts": [],
            "error": result.get("error"),
        }

    intel = MemoryIntelligence(db)
    allowed_ids = {int(m.id) for m in focus_mems if m.id is not None}
    by_id = {int(m.id): m for m in focus_mems if m.id is not None}

    for raw in proposals:
        if not isinstance(raw, dict):
            continue
        try:
            mid = int(raw.get("memory_id"))
        except (TypeError, ValueError):
            skipped.append({"reason": "bad_memory_id", "raw": raw})
            continue
        if mid not in allowed_ids:
            skipped.append({"reason": "unknown_id", "memory_id": mid})
            continue
        mem = by_id[mid]
        action = str(raw.get("action") or "REVIEW").upper()
        if action not in ("UPDATE", "SUPERSEDE", "REVIEW"):
            action = "REVIEW"
        content = normalize_memory_content(str(raw.get("content") or mem.content))
        if not content:
            skipped.append({"reason": "empty_content", "memory_id": mid})
            continue
        # Never auto-SUPERSEDE developer_confirmed without REVIEW
        if mem.source == "developer_confirmed" and action == "SUPERSEDE":
            action = "REVIEW"

        cand = MemoryCandidate(
            content=content,
            project=project,
            category=str(raw.get("category") or mem.category),
            importance=int(raw.get("importance") or mem.importance),
            confidence=float(
                raw.get("confidence") if raw.get("confidence") is not None else 0.7
            ),
            source="ai_inferred",
            reason=str(raw.get("reason") or "stale audit"),
            existing_memory_id=mid,
        )
        decision = MemoryDecision(
            action=action,
            confidence=float(cand.confidence or 0.7),
            reason=str(raw.get("reason") or "AI stale-memory audit"),
            is_durable=True,
            is_duplicate=False,
            is_similar=True,
            is_conflicting=action == "SUPERSEDE",
            existing_memory_id=mid,
            candidate=cand.to_dict(),
            related_memories=[{"id": mid, "content": mem.content, "source": mem.source}],
            llm_model=str(result.get("llm_model") or ""),
            llm_judged=True,
        )
        draft = intel._persist_draft(cand, decision, user, skip_curate=True)
        drafts.append(draft.to_dict())

    return {
        "project": project,
        "llm_audited": result.get("llm_audited"),
        "llm_model": result.get("llm_model"),
        "proposals": proposals,
        "drafts": drafts,
        "skipped": skipped,
        "error": result.get("error"),
        "evaluated": len(eval_dicts),
        "focused": len(focus_mems),
    }
