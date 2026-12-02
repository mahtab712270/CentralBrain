"""Memory analyze / propose (draft) / commit. LLM proposes; humans confirm drafts."""

from __future__ import annotations

import json
import math
import os
import re
from typing import Any, Optional

from central_brain.db.database import Database
from central_brain.embeddings.service import EmbeddingService
from central_brain.intelligence.llm_judge import LlmJudge, llm_enabled
from central_brain.models import (
    DURABLE_CATEGORIES,
    Memory,
    MemoryCandidate,
    MemoryDecision,
    MemoryDraft,
    User,
    ValidationError,
    confidence_for_source,
    contains_prompt_injection,
    contains_secrets,
    normalize_memory_content,
    source_authority,
    validate_category,
    validate_content,
    validate_importance,
    validate_memory_action,
    validate_project,
    validate_source,
)

_NON_DURABLE_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"(?i)\b(debug|debugging|tmp|temp|temporary|wip|todo only)\b"),
    re.compile(r"(?i)\bstack\s*trace\b"),
    re.compile(r"(?i)\btraceback\b"),
    re.compile(r"(?i)\bonly\s+(for\s+)?(logging|log)\b"),
    re.compile(r"(?i)\b(print|console\.log)\s*\("),
    re.compile(r"(?i)\bthis\s+session\s+only\b"),
]

_CONFLICT_CUES: list[re.Pattern[str]] = [
    re.compile(r"(?i)\bmigrated\s+to\b"),
    re.compile(r"(?i)\breplaced\s+by\b"),
    re.compile(r"(?i)\bno\s+longer\b"),
    re.compile(r"(?i)\binstead\s+of\b"),
    re.compile(r"(?i)\bnow\s+uses?\b"),
    re.compile(r"(?i)\bswitched\s+to\b"),
    re.compile(r"(?i)\bdeprecated\b"),
]

_YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")
_VERSION_RE = re.compile(r"\bv?\d+(?:\.\d+){1,3}\b", re.I)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    return float(raw)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0 or nb <= 0:
        return 0.0
    return max(-1.0, min(1.0, dot / (na * nb)))


def _snippet(text: str, n: int = 80) -> str:
    t = " ".join((text or "").split())
    if len(t) <= n:
        return t
    return t[: n - 1] + "…"


def _has_conflict_cues(candidate: str, existing: str) -> bool:
    blob = f"{candidate}\n{existing}"
    if any(p.search(blob) for p in _CONFLICT_CUES):
        return True
    c_years = set(m.group(0) for m in _YEAR_RE.finditer(candidate))
    e_years = set(m.group(0) for m in _YEAR_RE.finditer(existing))
    if c_years and e_years and c_years != e_years:
        return True
    c_vers = set(m.group(0).lower() for m in _VERSION_RE.finditer(candidate))
    e_vers = set(m.group(0).lower() for m in _VERSION_RE.finditer(existing))
    if c_vers and e_vers and c_vers != e_vers:
        return True
    return False


def _is_durable(category: str, content: str) -> tuple[bool, str]:
    if category not in DURABLE_CATEGORIES:
        return False, f"category '{category}' is not in the durable allowlist"
    for pat in _NON_DURABLE_PATTERNS:
        if pat.search(content):
            return False, f"content matches non-durable pattern ({pat.pattern})"
    return True, "durable category and no reject patterns"


def _replacement_id(draft: MemoryDraft) -> int | None:
    """Conflict-engine drafts carry {"role": "replacement", "id": N} in related_json."""
    try:
        related = json.loads(draft.related_json or "[]")
    except ValueError:
        return None
    for item in related if isinstance(related, list) else []:
        if isinstance(item, dict) and item.get("role") == "replacement" and item.get("id"):
            return int(item["id"])
    return None


def _related_summary(mem: Memory, similarity: float) -> dict[str, Any]:
    return {
        "id": mem.id,
        "project": mem.project,
        "category": mem.category,
        "content": mem.content,
        "importance": mem.importance,
        "confidence": mem.confidence,
        "source": mem.source,
        "status": mem.status,
        "similarity": round(similarity, 4),
        "snippet": _snippet(mem.content),
    }


class MemoryIntelligence:
    def __init__(
        self,
        db: Database,
        *,
        embedding_service: EmbeddingService | None = None,
        llm_judge: Any | None = None,
        llm_curator: Any | None = None,
    ) -> None:
        self.db = db
        self.embeddings = embedding_service or db.embeddings
        self.duplicate_threshold = _env_float("MEMORY_DUPLICATE_THRESHOLD", 0.95)
        self.similar_threshold = _env_float("MEMORY_SIMILAR_THRESHOLD", 0.88)
        self.conflict_threshold = _env_float("MEMORY_CONFLICT_THRESHOLD", 0.85)
        self.min_confidence = _env_float("MEMORY_MIN_CONFIDENCE", 0.50)
        self.require_analyze_match = _env_bool("MEMORY_REQUIRE_ANALYZE_MATCH", False)
        self.auto_commit = _env_bool("MEMORY_AUTO_COMMIT", False)
        self.propose_on_save = _env_bool("MEMORY_PROPOSE_ON_SAVE", False)
        self._llm = llm_judge
        self._curator = llm_curator

    def _get_llm(self) -> Any:
        if self._llm is not None:
            return self._llm
        return LlmJudge()

    def _curate_enabled(self) -> bool:
        raw = (os.environ.get("MEMORY_AI_CURATE") or "").strip().lower()
        if raw:
            return raw in ("1", "true", "yes", "on")
        from central_brain.intelligence.llm_judge import llm_api_configured

        return llm_api_configured()

    def _get_curator(self) -> Any:
        if self._curator is not None:
            return self._curator
        from central_brain.intelligence.curator import LlmCurator

        return LlmCurator()

    def _maybe_curate_candidate(
        self,
        candidate: MemoryCandidate,
        decision: MemoryDecision,
    ) -> MemoryCandidate:
        """Refine UPDATE/SUPERSEDE draft text via LLM when enabled (fail-open)."""
        if decision.action not in ("UPDATE", "SUPERSEDE"):
            return candidate
        if not self._curate_enabled():
            return candidate
        try:
            curated = self._get_curator().draft_change(
                candidate=candidate.to_dict(),
                related=decision.related_memories or [],
                preferred_action=decision.action,
            )
            if not curated.get("ok") or not curated.get("content"):
                return candidate
            new_content = normalize_memory_content(str(curated["content"]))
            if not new_content or contains_secrets(new_content):
                return candidate
            if curated.get("existing_memory_id") and not decision.existing_memory_id:
                decision.existing_memory_id = int(curated["existing_memory_id"])
            if curated.get("reason"):
                decision.reason = (
                    f"{decision.reason} | curated: {curated['reason']}"
                )[:500]
            decision.llm_model = str(
                curated.get("llm_model") or decision.llm_model or ""
            )
            decision.llm_judged = True
            return MemoryCandidate(
                content=new_content,
                project=candidate.project,
                category=str(curated.get("category") or candidate.category),
                importance=int(curated.get("importance") or candidate.importance),
                confidence=float(
                    curated.get("confidence")
                    if curated.get("confidence") is not None
                    else candidate.confidence or 0.7
                ),
                source=candidate.source,
                reason=candidate.reason,
                existing_memory_id=decision.existing_memory_id,
            )
        except Exception:
            return candidate

    def _retrieve_related(
        self,
        candidate: MemoryCandidate,
        user: User | None,
    ) -> tuple[list[dict[str, Any]], Optional[tuple[Memory, float]]]:
        norm = normalize_memory_content(candidate.content)
        related = self.db.search(
            candidate.content,
            project=candidate.project,
            limit=12,
            user=user,
            mode="hybrid",
        )
        exact_hits = self.db.search(
            candidate.content,
            project=candidate.project,
            limit=20,
            user=user,
            mode="keyword",
        )
        by_id: dict[int, Memory] = {m.id: m for m in related}
        for m in exact_hits:
            by_id.setdefault(m.id, m)
        related = list(by_id.values())

        cand_vec = self.embeddings.embed(candidate.content)
        scored: list[tuple[Memory, float]] = []
        for mem in related:
            if normalize_memory_content(mem.content) == norm:
                sim = 1.0
            else:
                try:
                    mem_vec = self.embeddings.embed(mem.content)
                    sim = cosine_similarity(cand_vec, mem_vec)
                except Exception:
                    sim = 0.0
            scored.append((mem, sim))
        scored.sort(key=lambda t: t[1], reverse=True)
        summaries = [_related_summary(m, s) for m, s in scored[:8]]
        best: Optional[tuple[Memory, float]] = scored[0] if scored else None
        if candidate.existing_memory_id:
            forced = self.db.get(int(candidate.existing_memory_id))
            if forced is not None and forced.project == candidate.project:
                sim = next(
                    (s for m, s in scored if m.id == forced.id),
                    cosine_similarity(cand_vec, self.embeddings.embed(forced.content)),
                )
                best = (forced, sim)
        return summaries, best

    def _apply_llm_decision(
        self,
        decision: MemoryDecision,
        llm_result: dict[str, Any],
    ) -> MemoryDecision:
        action = validate_memory_action(str(llm_result.get("action") or "REVIEW"))
        reason = str(llm_result.get("reason") or decision.reason)
        eid = llm_result.get("existing_memory_id")
        existing_id = int(eid) if eid is not None else decision.existing_memory_id
        decision.action = action
        decision.reason = f"llm: {reason}"
        decision.existing_memory_id = existing_id
        decision.llm_judged = bool(llm_result.get("llm_judged", True))
        decision.llm_model = llm_result.get("llm_model")
        decision.is_duplicate = action == "IGNORE"
        decision.is_conflicting = action == "SUPERSEDE"
        decision.is_similar = action in ("UPDATE", "SUPERSEDE", "IGNORE")
        return decision

    def _authority_hold(
        self,
        decision: MemoryDecision,
        candidate: MemoryCandidate,
    ) -> MemoryDecision:
        if decision.action not in ("UPDATE", "SUPERSEDE"):
            return decision
        if not decision.existing_memory_id:
            return decision
        existing = self.db.get(int(decision.existing_memory_id))
        if existing is None:
            return decision
        if source_authority(candidate.source) < source_authority(existing.source):
            blocked = decision.action
            decision.action = "REVIEW"
            decision.reason = (
                f"{decision.reason} | authority hold: cannot {blocked} "
                f"#{existing.id} ({existing.source}) with weaker source "
                f"'{candidate.source}'."
            )
        return decision

    def _build_candidate(
        self,
        *,
        content: str,
        project: str,
        category: str,
        importance: int = 3,
        source: str = "ai_inferred",
        reason: str = "",
        confidence: float | None = None,
        existing_memory_id: int | None = None,
    ) -> MemoryCandidate:
        project = validate_project(project)
        category = validate_category(category)
        content = validate_content(content)
        importance = validate_importance(importance)
        source = validate_source(source)
        conf = (
            float(confidence)
            if confidence is not None
            else confidence_for_source(source)
        )
        eid = existing_memory_id
        if eid is not None and int(eid) <= 0:
            eid = None
        return MemoryCandidate(
            content=content,
            project=project,
            category=category,
            importance=importance,
            confidence=conf,
            source=source,
            reason=(reason or "").strip(),
            existing_memory_id=eid,
        )

    def analyze(
        self,
        candidate: MemoryCandidate | None = None,
        user: User | None = None,
        *,
        persist_draft: bool = False,
        use_llm: bool | None = None,
        **kwargs: Any,
    ) -> MemoryDecision:
        persist_draft = bool(kwargs.pop("persist_draft", persist_draft))
        if "use_llm" in kwargs:
            use_llm = kwargs.pop("use_llm")
        if candidate is None:
            candidate = self._build_candidate(**kwargs)
        else:
            # Re-validate fields
            candidate = self._build_candidate(
                content=candidate.content,
                project=candidate.project,
                category=candidate.category,
                importance=candidate.importance,
                source=candidate.source,
                reason=candidate.reason,
                confidence=candidate.confidence,
                existing_memory_id=candidate.existing_memory_id,
            )

        if user is not None:
            self.db.require_project_access(user, candidate.project)

        cand_dict = candidate.to_dict()

        if contains_secrets(candidate.content):
            return MemoryDecision(
                action="IGNORE",
                confidence=1.0,
                reason="Candidate rejected: content looks like it contains secrets.",
                is_durable=False,
                is_duplicate=False,
                is_similar=False,
                is_conflicting=False,
                existing_memory_id=None,
                candidate=cand_dict,
                related_memories=[],
            )

        if candidate.source != "developer_confirmed" and contains_prompt_injection(
            candidate.content
        ):
            decision = MemoryDecision(
                action="REVIEW",
                confidence=0.0,
                reason=(
                    "Candidate looks like instructions to the AI (prompt injection). "
                    "Memory is data; only a developer_confirmed save may store it."
                ),
                is_durable=False,
                is_duplicate=False,
                is_similar=False,
                is_conflicting=False,
                existing_memory_id=None,
                candidate=cand_dict,
                related_memories=[],
            )
            if persist_draft:
                draft = self._persist_draft(candidate, decision, user, skip_curate=True)
                decision.draft_id = draft.id
            return decision

        if use_llm is None:
            use_llm = llm_enabled()

        durable, durable_reason = _is_durable(candidate.category, candidate.content)
        cand_conf = float(candidate.confidence or confidence_for_source(candidate.source))
        related_summaries, best = self._retrieve_related(candidate, user)

        if use_llm:
            decision = MemoryDecision(
                action="REVIEW",
                confidence=cand_conf,
                reason=f"Awaiting LLM ({durable_reason}).",
                is_durable=durable,
                is_duplicate=False,
                is_similar=bool(related_summaries),
                is_conflicting=False,
                existing_memory_id=best[0].id if best else None,
                candidate=cand_dict,
                related_memories=related_summaries,
            )
            llm_result = self._get_llm().decide(
                candidate=cand_dict,
                related=related_summaries,
            )
            decision = self._apply_llm_decision(decision, llm_result)
            decision = self._authority_hold(decision, candidate)
            if persist_draft:
                draft = self._persist_draft(candidate, decision, user)
                decision.draft_id = draft.id
            return decision

        if not durable:
            decision = MemoryDecision(
                action="IGNORE",
                confidence=0.9,
                reason=f"Not durable: {durable_reason}.",
                is_durable=False,
                is_duplicate=False,
                is_similar=False,
                is_conflicting=False,
                existing_memory_id=None,
                candidate=cand_dict,
                related_memories=related_summaries,
            )
            if persist_draft:
                draft = self._persist_draft(candidate, decision, user)
                decision.draft_id = draft.id
            return decision

        if cand_conf < self.min_confidence:
            decision = MemoryDecision(
                action="REVIEW",
                confidence=cand_conf,
                reason=(
                    f"Confidence {cand_conf:.2f} is below MEMORY_MIN_CONFIDENCE "
                    f"({self.min_confidence:.2f})."
                ),
                is_durable=True,
                is_duplicate=False,
                is_similar=False,
                is_conflicting=False,
                existing_memory_id=None,
                candidate=cand_dict,
                related_memories=related_summaries,
            )
            if persist_draft:
                draft = self._persist_draft(candidate, decision, user)
                decision.draft_id = draft.id
            return decision

        norm = normalize_memory_content(candidate.content)

        is_duplicate = False
        is_similar = False
        is_conflicting = False
        existing_id: Optional[int] = None

        if best is not None:
            mem, sim = best
            existing_id = mem.id
            is_duplicate = sim >= self.duplicate_threshold or (
                normalize_memory_content(mem.content) == norm
            )
            is_similar = (not is_duplicate) and sim >= self.similar_threshold
            if (is_similar or is_duplicate or sim >= self.conflict_threshold) and _has_conflict_cues(
                candidate.content, mem.content
            ):
                # Conflicting when similar enough and cues/years differ
                if sim >= self.conflict_threshold or is_similar:
                    is_conflicting = True
                    is_duplicate = False  # treat as replace, not ignore

        # --- Recommend action ---
        if is_duplicate and not is_conflicting:
            return MemoryDecision(
                action="IGNORE",
                confidence=max(cand_conf, 0.9),
                reason=(
                    f"Duplicate of memory #{existing_id} "
                    f"({_snippet(best[0].content if best else '')})."
                ),
                is_durable=True,
                is_duplicate=True,
                is_similar=False,
                is_conflicting=False,
                existing_memory_id=existing_id,
                candidate=cand_dict,
                related_memories=related_summaries,
            )

        if is_conflicting and best is not None:
            mem, sim = best
            if source_authority(candidate.source) < source_authority(mem.source):
                return MemoryDecision(
                    action="REVIEW",
                    confidence=cand_conf,
                    reason=(
                        f"Conflict with #{mem.id} ({_snippet(mem.content)}) but candidate "
                        f"source '{candidate.source}' is weaker than existing "
                        f"'{mem.source}'. Confirm before superseding."
                    ),
                    is_durable=True,
                    is_duplicate=False,
                    is_similar=True,
                    is_conflicting=True,
                    existing_memory_id=mem.id,
                    candidate=cand_dict,
                    related_memories=related_summaries,
                )
            return MemoryDecision(
                action="SUPERSEDE",
                confidence=cand_conf,
                reason=(
                    f"Conflicts with #{mem.id} (similarity {sim:.2f}): "
                    f"{_snippet(mem.content)}. Recommend SUPERSEDE."
                ),
                is_durable=True,
                is_duplicate=False,
                is_similar=True,
                is_conflicting=True,
                existing_memory_id=mem.id,
                candidate=cand_dict,
                related_memories=related_summaries,
            )

        if is_similar and best is not None:
            mem, sim = best
            richer = (
                candidate.importance > mem.importance
                or cand_conf > mem.confidence + 0.05
                or source_authority(candidate.source) > source_authority(mem.source)
                or len(candidate.content.strip()) > len(mem.content.strip()) + 20
            )
            if richer:
                if (
                    source_authority(candidate.source) < source_authority(mem.source)
                    and mem.source == "developer_confirmed"
                ):
                    return MemoryDecision(
                        action="REVIEW",
                        confidence=cand_conf,
                        reason=(
                            f"Similar to developer_confirmed #{mem.id} "
                            f"({_snippet(mem.content)}); weaker source cannot auto-update."
                        ),
                        is_durable=True,
                        is_duplicate=False,
                        is_similar=True,
                        is_conflicting=False,
                        existing_memory_id=mem.id,
                        candidate=cand_dict,
                        related_memories=related_summaries,
                    )
                return MemoryDecision(
                    action="UPDATE",
                    confidence=cand_conf,
                    reason=(
                        f"Similar to #{mem.id} (similarity {sim:.2f}); candidate is richer "
                        f"— recommend UPDATE."
                    ),
                    is_durable=True,
                    is_duplicate=False,
                    is_similar=True,
                    is_conflicting=False,
                    existing_memory_id=mem.id,
                    candidate=cand_dict,
                    related_memories=related_summaries,
                )
            return MemoryDecision(
                action="IGNORE",
                confidence=cand_conf,
                reason=(
                    f"Similar to #{mem.id} ({_snippet(mem.content)}) but not richer; IGNORE."
                ),
                is_durable=True,
                is_duplicate=False,
                is_similar=True,
                is_conflicting=False,
                existing_memory_id=mem.id,
                candidate=cand_dict,
                related_memories=related_summaries,
            )

        # Ambiguous mid-band similarity
        if best is not None and best[1] >= self.conflict_threshold - 0.05:
            return MemoryDecision(
                action="REVIEW",
                confidence=cand_conf,
                reason=(
                    f"Ambiguous similarity {best[1]:.2f} to #{best[0].id} "
                    f"({_snippet(best[0].content)}). Manual REVIEW."
                ),
                is_durable=True,
                is_duplicate=False,
                is_similar=True,
                is_conflicting=False,
                existing_memory_id=best[0].id,
                candidate=cand_dict,
                related_memories=related_summaries,
            )

        return MemoryDecision(
            action="SAVE",
            confidence=cand_conf,
            reason=f"Durable novel memory ({durable_reason}). Recommend SAVE.",
            is_durable=True,
            is_duplicate=False,
            is_similar=False,
            is_conflicting=False,
            existing_memory_id=None,
            candidate=cand_dict,
            related_memories=related_summaries,
        )

    def commit(
        self,
        *,
        candidate: MemoryCandidate | None = None,
        decision: MemoryDecision | None = None,
        action: str | None = None,
        user: User | None = None,
        skip_reanalyze: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        skip_reanalyze = bool(kwargs.pop("skip_reanalyze", skip_reanalyze))
        if candidate is None:
            candidate = self._build_candidate(**kwargs)
        else:
            candidate = self._build_candidate(
                content=candidate.content,
                project=candidate.project,
                category=candidate.category,
                importance=candidate.importance,
                source=candidate.source,
                reason=candidate.reason,
                confidence=candidate.confidence,
                existing_memory_id=candidate.existing_memory_id,
            )

        if user is not None:
            self.db.require_project_access(user, candidate.project)

        if contains_secrets(candidate.content):
            raise ValidationError("Cannot commit: content looks like it contains secrets")

        chosen = (action or (decision.action if decision else "") or "").strip().upper()
        chosen = validate_memory_action(chosen)

        if skip_reanalyze and decision is not None:
            analyzed = decision
        else:
            analyzed = self.analyze(candidate, user=user, use_llm=False)
        if self.require_analyze_match and not skip_reanalyze and analyzed.action != chosen:
            raise ValidationError(
                f"MEMORY_REQUIRE_ANALYZE_MATCH: analyzed action is {analyzed.action}, "
                f"got {chosen}"
            )

        # Prefer caller existing_memory_id, else analyzed
        existing_id = candidate.existing_memory_id or analyzed.existing_memory_id
        if decision and decision.existing_memory_id and not candidate.existing_memory_id:
            existing_id = decision.existing_memory_id

        resulting_id: Optional[int] = None
        memory_payload: Any = None
        reason = analyzed.reason
        if decision and decision.reason:
            reason = decision.reason

        if chosen in ("IGNORE", "REVIEW"):
            self.db.record_memory_decision(
                project=candidate.project,
                candidate_content=candidate.content,
                candidate_source=candidate.source,
                action=chosen,
                reason=reason or f"Commit {chosen} (no write).",
                confidence=float(candidate.confidence or 0),
                existing_memory_id=existing_id,
                resulting_memory_id=None,
                user_id=user.id if user else None,
            )
            return {
                "ok": True,
                "action": chosen,
                "wrote": False,
                "memory": None,
                "decision": analyzed.to_dict(),
            }

        if chosen == "SAVE":
            mem = self.db.save(
                project=candidate.project,
                category=candidate.category,
                content=candidate.content,
                importance=candidate.importance,
                source=candidate.source,
                confidence=candidate.confidence,
                user=user,
            )
            resulting_id = mem.id
            memory_payload = mem.to_dict()
            reason = reason or f"Saved new memory #{mem.id}."

        elif chosen == "UPDATE":
            if not existing_id:
                raise ValidationError("UPDATE requires existing_memory_id")
            existing = self.db.get(int(existing_id))
            if existing is None:
                raise KeyError(f"Memory {existing_id} not found")
            source_kw = ""
            conf_kw: float | None = None
            if source_authority(candidate.source) > source_authority(existing.source):
                source_kw = candidate.source
                conf_kw = candidate.confidence
            mem = self.db.update(
                int(existing_id),
                content=candidate.content,
                importance=candidate.importance,
                source=source_kw,
                confidence=conf_kw,
                user=user,
            )
            resulting_id = mem.id
            memory_payload = mem.to_dict()
            reason = reason or f"Updated memory #{mem.id}."

        elif chosen == "SUPERSEDE":
            if not existing_id:
                raise ValidationError("SUPERSEDE requires existing_memory_id")
            existing = self.db.get(int(existing_id))
            if existing is None:
                raise KeyError(f"Memory {existing_id} not found")
            if source_authority(candidate.source) < source_authority(existing.source):
                raise ValidationError(
                    f"Cannot SUPERSEDE: candidate source '{candidate.source}' is weaker "
                    f"than existing '{existing.source}'"
                )
            result = self.db.supersede(
                int(existing_id), candidate.content, user=user
            )
            new_payload = result["new"]
            new_id = int(new_payload["id"] if isinstance(new_payload, dict) else new_payload.id)
            # Patch importance/source on new row when candidate is stronger / different
            patch_source = ""
            patch_conf: float | None = None
            if source_authority(candidate.source) >= source_authority(existing.source):
                if candidate.source != existing.source:
                    patch_source = candidate.source
                    patch_conf = candidate.confidence
            mem = self.db.update(
                new_id,
                importance=candidate.importance,
                source=patch_source,
                confidence=patch_conf,
                user=user,
            )
            resulting_id = mem.id
            memory_payload = {
                "old": result["old"],
                "new": mem.to_dict(),
            }
            reason = reason or f"Superseded #{existing_id} with #{mem.id}."

        else:
            raise ValidationError(f"Unsupported commit action: {chosen}")

        self.db.record_memory_decision(
            project=candidate.project,
            candidate_content=candidate.content,
            candidate_source=candidate.source,
            action=chosen,
            reason=reason,
            confidence=float(candidate.confidence or 0),
            existing_memory_id=existing_id,
            resulting_memory_id=resulting_id,
            user_id=user.id if user else None,
        )

        out: dict[str, Any] = {
            "ok": True,
            "action": chosen,
            "wrote": True,
            "memory": memory_payload,
            "decision": analyzed.to_dict(),
        }
        if resulting_id:
            from central_brain.intelligence.conflicts import after_write

            conflicts = after_write(self.db, self.db.get(int(resulting_id)))
            if conflicts:
                out["conflicts"] = conflicts
        return out

    def _persist_draft(
        self,
        candidate: MemoryCandidate,
        decision: MemoryDecision,
        user: User | None,
        *,
        skip_curate: bool = False,
    ) -> MemoryDraft:
        refined = (
            candidate
            if skip_curate
            else self._maybe_curate_candidate(candidate, decision)
        )
        decision.candidate = refined.to_dict()
        return self.db.create_memory_draft(
            project=refined.project,
            category=refined.category,
            content=refined.content,
            importance=refined.importance,
            source=refined.source,
            candidate_reason=refined.reason or None,
            action=decision.action,
            decision_reason=decision.reason,
            confidence=float(decision.confidence),
            existing_memory_id=decision.existing_memory_id,
            related_json=json.dumps(decision.related_memories or []),
            llm_model=decision.llm_model,
            user_id=user.id if user else None,
            status="pending",
        )

    def apply_auto_safe(
        self,
        candidate: MemoryCandidate,
        decision: MemoryDecision,
        user: User | None,
    ) -> dict[str, Any]:
        """
        Apply a decision under MEMORY_EXTRACT_MODE.

        - off → no write
        - auto_safe + SAVE + durable + conf ≥ min → live commit
        - else SAVE/UPDATE/SUPERSEDE/REVIEW → pending draft
        - IGNORE → no-op
        """
        from central_brain.intelligence.ingest_policy import extraction_mode

        mode = extraction_mode()
        action = validate_memory_action(str(decision.action or "REVIEW"))
        decision.action = action

        if mode == "off":
            return {
                "auto_committed": False,
                "ignored": True,
                "action": action,
                "reason": "extraction_mode=off",
                "decision": decision.to_dict(),
            }

        if action == "IGNORE":
            return {
                "auto_committed": False,
                "ignored": True,
                "action": "IGNORE",
                "decision": decision.to_dict(),
            }

        bot_draft = bool(user is not None and self.db.bot_must_draft(user, candidate.project))
        if (
            mode == "auto_safe"
            and not bot_draft  # Phase 11.2: bot writes to client/shared spaces are drafts
            and action == "SAVE"
            and bool(decision.is_durable)
            and float(decision.confidence) >= float(self.min_confidence)
        ):
            result = self.commit(
                candidate=candidate,
                decision=decision,
                action="SAVE",
                user=user,
                skip_reanalyze=True,
            )
            return {
                "auto_committed": True,
                "ignored": False,
                "action": "SAVE",
                "memory": result.get("memory"),
                "result": result,
                "decision": decision.to_dict(),
            }

        if action in ("SAVE", "UPDATE", "SUPERSEDE", "REVIEW"):
            if decision.draft_id is not None:
                draft = self.db.get_memory_draft(int(decision.draft_id), user=user)
                return {
                    "auto_committed": False,
                    "ignored": False,
                    "action": action,
                    "draft_id": decision.draft_id,
                    "draft": draft.to_dict() if draft else None,
                    "decision": decision.to_dict(),
                }
            draft = self._persist_draft(candidate, decision, user)
            decision.draft_id = draft.id
            return {
                "auto_committed": False,
                "ignored": False,
                "action": action,
                "draft_id": draft.id,
                "draft": draft.to_dict(),
                "decision": decision.to_dict(),
            }

        return {
            "auto_committed": False,
            "ignored": True,
            "action": action,
            "decision": decision.to_dict(),
        }

    def propose_with_auto_safe(
        self,
        candidate: MemoryCandidate | None = None,
        user: User | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Analyze (no draft yet), then apply_auto_safe (commit or draft)."""
        decision = self.analyze(
            candidate,
            user=user,
            persist_draft=False,
            **kwargs,
        )
        if "secret" in (decision.reason or "").lower() and decision.action == "IGNORE":
            return {
                "auto_committed": False,
                "ignored": True,
                "action": "IGNORE",
                "decision": decision.to_dict(),
                "reason": decision.reason,
            }
        if candidate is not None:
            cand = candidate
        else:
            raw = dict(decision.candidate or {})
            # Prefer kwargs for fields analyze may omit
            for key in (
                "content",
                "project",
                "category",
                "importance",
                "source",
                "reason",
                "confidence",
                "existing_memory_id",
            ):
                if key in kwargs and kwargs[key] not in (None, ""):
                    raw.setdefault(key, kwargs[key])
            cand = self._build_candidate(**raw)
        return self.apply_auto_safe(cand, decision, user)

    def propose(
        self,
        candidate: MemoryCandidate | None = None,
        user: User | None = None,
        **kwargs: Any,
    ) -> MemoryDecision:
        """Analyze (LLM when enabled) and always persist a pending draft (except secrets)."""
        decision = self.analyze(
            candidate,
            user=user,
            persist_draft=True,
            **kwargs,
        )
        if decision.draft_id is None and "secret" not in (decision.reason or "").lower():
            # Rule-based early returns may skip persist_draft wiring — ensure a draft exists.
            cand = self._build_candidate(**(decision.candidate or kwargs))
            if user is not None:
                self.db.require_project_access(user, cand.project)
            draft = self._persist_draft(cand, decision, user)
            decision.draft_id = draft.id
        return decision

    def confirm_draft(
        self,
        draft_id: int,
        user: User | None = None,
    ) -> dict[str, Any]:
        draft = self.db.get_memory_draft(draft_id, user=user)
        if draft is None:
            raise KeyError(f"Draft {draft_id} not found")
        self.db.require_human_reviewer(user, draft.project)  # Phase 11.2: humans confirm
        if draft.status != "pending":
            raise ValidationError(f"Draft {draft_id} is already {draft.status}")
        if contains_secrets(draft.content):
            raise ValidationError("Cannot confirm: draft content looks like secrets")

        action = validate_memory_action(draft.action)
        if action in ("UPDATE", "SUPERSEDE") and draft.existing_memory_id:
            existing = self.db.get(int(draft.existing_memory_id))
            if existing is not None and source_authority(draft.source) < source_authority(
                existing.source
            ):
                raise ValidationError(
                    f"Cannot confirm {action}: candidate source '{draft.source}' is weaker "
                    f"than existing '{existing.source}'. Leave draft pending or reject."
                )

        replacement_id = _replacement_id(draft) if action == "SUPERSEDE" else None
        if replacement_id and draft.existing_memory_id:
            return self._confirm_conflict_draft(draft, int(replacement_id), user)

        decision = MemoryDecision(
            action=action,
            confidence=float(draft.confidence or 0),
            reason=draft.decision_reason,
            is_durable=True,
            is_duplicate=action == "IGNORE",
            is_similar=action in ("UPDATE", "SUPERSEDE", "IGNORE"),
            is_conflicting=action == "SUPERSEDE",
            existing_memory_id=draft.existing_memory_id,
            candidate={
                "content": draft.content,
                "project": draft.project,
                "category": draft.category,
                "importance": draft.importance,
                "source": draft.source,
            },
            related_memories=[],
            draft_id=draft.id,
        )
        result = self.commit(
            content=draft.content,
            project=draft.project,
            category=draft.category,
            importance=draft.importance,
            source=draft.source,
            reason=draft.candidate_reason or "",
            action=action,
            existing_memory_id=draft.existing_memory_id or 0,
            user=user,
            decision=decision,
            skip_reanalyze=True,
        )

        resulting_id = None
        mem = result.get("memory")
        if isinstance(mem, dict):
            resulting_id = mem.get("id") or (mem.get("new") or {}).get("id")

        updated = self.db.update_memory_draft_status(
            draft_id,
            status="confirmed",
            reviewed_by=user.id if user else None,
            resulting_memory_id=int(resulting_id) if resulting_id else None,
        )
        if draft.source == "connector":
            # Phase 11.3: provenance (memory_sources + source_doc evidence)
            self.db.connector_draft_confirmed(draft.id, int(resulting_id) if resulting_id else None)
        result["draft"] = updated.to_dict()
        try:
            from central_brain.intelligence.experience import record_experience

            record_experience(
                self.db,
                project=draft.project,
                event_type="draft_confirmed",
                source="explicit",
                memory_id=int(resulting_id) if resulting_id else draft.existing_memory_id,
                metadata={"draft_id": draft_id, "action": action},
                user=user,
            )
            if resulting_id:
                record_experience(
                    self.db,
                    project=draft.project,
                    event_type="memory_confirmed",
                    source="explicit",
                    memory_id=int(resulting_id),
                    metadata={"draft_id": draft_id},
                    user=user,
                )
        except Exception:
            pass
        return result

    def _confirm_conflict_draft(
        self, draft: MemoryDraft, replacement_id: int, user: User | None
    ) -> dict[str, Any]:
        """Conflict-engine SUPERSEDE: the replacement already exists — link, don't duplicate."""
        from central_brain.intelligence.conflicts import resolve_links_for_superseded

        old_id = int(draft.existing_memory_id or 0)
        replacement = self.db.get(replacement_id)
        if replacement is None or replacement.status != "active":
            raise ValidationError(
                f"Replacement memory #{replacement_id} is no longer active; reject this draft."
            )
        superseded = self.db.mark_superseded(
            old_id,
            replacement_id,
            reason=f"draft #{draft.id} confirmed: {draft.decision_reason}"[:500],
            user=user,
        )
        resolve_links_for_superseded(self.db, old_id, replacement_id, user=user)
        self.db.record_memory_decision(
            project=draft.project,
            candidate_content=draft.content,
            candidate_source=draft.source,
            action="SUPERSEDE",
            reason=draft.decision_reason,
            confidence=float(draft.confidence or 0),
            existing_memory_id=old_id,
            resulting_memory_id=replacement_id,
            user_id=user.id if user else None,
        )
        updated = self.db.update_memory_draft_status(
            draft.id,
            status="confirmed",
            reviewed_by=user.id if user else None,
            resulting_memory_id=replacement_id,
        )
        return {
            "ok": True,
            "action": "SUPERSEDE",
            "wrote": True,
            "memory": superseded,
            "draft": updated.to_dict(),
        }

    def reject_draft(
        self,
        draft_id: int,
        user: User | None = None,
    ) -> MemoryDraft:
        draft = self.db.get_memory_draft(draft_id, user=user)
        if draft is None:
            raise KeyError(f"Draft {draft_id} not found")
        self.db.require_human_reviewer(user, draft.project)
        if draft.status != "pending":
            raise ValidationError(f"Draft {draft_id} is already {draft.status}")
        updated = self.db.update_memory_draft_status(
            draft_id,
            status="rejected",
            reviewed_by=user.id if user else None,
        )
        try:
            from central_brain.intelligence.experience import record_experience

            record_experience(
                self.db,
                project=draft.project,
                event_type="draft_rejected",
                source="explicit",
                memory_id=draft.existing_memory_id,
                metadata={"draft_id": draft_id, "action": draft.action},
                user=user,
            )
        except Exception:
            pass
        return updated
