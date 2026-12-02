"""Hybrid conversation → MemoryCandidate extraction (LLM + rules fallback)."""

from __future__ import annotations

import logging
import re
from typing import Any

from central_brain.intelligence.ingest_policy import extract_use_llm
from central_brain.intelligence.llm_judge import LlmExtractor
from central_brain.models import (
    CATEGORIES,
    DURABLE_CATEGORIES,
    MEMORY_LINK_TYPES,
    MemoryCandidate,
    contains_secrets,
    normalize_memory_content,
    validate_category,
    validate_importance,
)

logger = logging.getLogger(__name__)

_GREETING_ONLY = re.compile(
    r"(?i)^(hi|hello|hey|thanks|thank you|ok|okay|sure|yes|no|yep|nope)[.!]?$"
)

_SPECULATION = [
    re.compile(r"(?i)^\s*(maybe|perhaps|i think|i guess|could be|what if|let'?s try)\b"),
    re.compile(r"(?i)\b(might|possibly|not sure)\b"),
]

_REJECT = [
    re.compile(r"(?i)\b(stack\s*trace|traceback)\b"),
    re.compile(r"(?i)\b(console\.log|print\s*\()\b"),
    re.compile(r"(?i)\b(tmp|temporary|wip|this session only)\b"),
    re.compile(r"(?i)^\s*(run this|still getting the error)\b"),
    re.compile(r"(?i)^\s*(def |class |function |import |from )\b"),
    re.compile(r"(?i)^\s*```"),
]

_CUES: list[tuple[re.Pattern[str], str, int, float]] = [
    # pattern, category hint, importance, confidence
    (re.compile(r"(?i)\bwe decided\b"), "decision", 5, 0.9),
    (re.compile(r"(?i)\bfrom now on\b"), "convention", 4, 0.88),
    (re.compile(r"(?i)\bthe (project|system|app(lication)?)\s+uses\b"), "architecture", 4, 0.88),
    (re.compile(r"(?i)\bwe are using\b"), "architecture", 4, 0.85),
    (re.compile(r"(?i)\bthe api requires\b"), "api", 5, 0.9),
    (re.compile(r"(?i)\b(database|queries?)\s+must\b"), "database", 5, 0.9),
    (re.compile(r"(?i)\b(business rule|the rule is)\b"), "business_rule", 5, 0.9),
    (re.compile(r"(?i)\bwe confirmed\b"), "decision", 4, 0.88),
    (re.compile(r"(?i)\bstandard approach\b"), "convention", 4, 0.85),
    (re.compile(r"(?i)\bpostgresql\b"), "database", 4, 0.8),
    (re.compile(r"(?i)\b(project acl|enforce.*acl)\b"), "database", 5, 0.9),
    (re.compile(r"(?i)\b(connection pool|pool exhaustion)\b"), "infrastructure", 4, 0.85),
    (re.compile(r"(?i)\blocal (bge )?embeddings?\b"), "architecture", 4, 0.85),
]


def _split_utterances(conversation: str) -> list[str]:
    text = (conversation or "").strip()
    if not text:
        return []
    parts = re.split(r"[\n\r]+|(?<=[.!?])\s+", text)
    return [p.strip() for p in parts if p and p.strip()]


def _is_pure_noise(text: str) -> bool:
    t = text.strip()
    if not t or len(t) < 12:
        return True
    if _GREETING_ONLY.match(t):
        return True
    for pat in _SPECULATION:
        if pat.search(t):
            return True
    for pat in _REJECT:
        if pat.search(t):
            return True
    return False


def _guess_category(text: str, hint: str) -> str:
    lower = text.lower()
    if "api" in lower or "endpoint" in lower:
        return "api"
    if "sql" in lower or "postgres" in lower or "database" in lower or "acl" in lower:
        return "database"
    if "business" in lower or "psr" in lower or "outlet" in lower:
        return "business_rule"
    if "bug" in lower or "workaround" in lower or "pool exhaustion" in lower:
        return "bug" if "bug" in lower or "workaround" in lower else "infrastructure"
    if "embed" in lower or "architecture" in lower:
        return "architecture"
    if hint in CATEGORIES:
        return hint
    return "decision"


def _normalize_candidate_dict(
    raw: dict[str, Any],
    *,
    project: str,
    source: str,
) -> MemoryCandidate | None:
    content = normalize_memory_content(str(raw.get("content") or ""))
    if not content or len(content) < 12:
        return None
    if contains_secrets(content):
        return None
    if _is_pure_noise(content):
        return None
    cat_raw = str(raw.get("category") or "decision").strip().lower()
    try:
        category = validate_category(cat_raw if cat_raw in CATEGORIES else "decision")
    except Exception:
        category = "decision"
    try:
        importance = validate_importance(int(raw.get("importance") or 3))
    except Exception:
        importance = 3
    try:
        confidence = float(raw.get("confidence") if raw.get("confidence") is not None else 0.7)
    except (TypeError, ValueError):
        confidence = 0.7
    confidence = max(0.0, min(1.0, confidence))
    reason = str(raw.get("reason") or "extracted from conversation").strip()
    return MemoryCandidate(
        content=content,
        project=project,
        category=category,
        importance=importance,
        confidence=confidence,
        source=source,
        reason=reason,
    )


def _normalize_provisional_links(
    raw_links: list[Any],
    *,
    n_candidates: int,
) -> list[dict[str, Any]]:
    """Normalize LLM provisional links (by candidate index). Suggestions only."""
    out: list[dict[str, Any]] = []
    if n_candidates < 2:
        return out
    for item in raw_links or []:
        if not isinstance(item, dict):
            continue
        try:
            fi = int(item.get("from_index"))
            ti = int(item.get("to_index"))
        except (TypeError, ValueError):
            continue
        if fi == ti or fi < 0 or ti < 0 or fi >= n_candidates or ti >= n_candidates:
            continue
        rel = str(item.get("relationship") or "related_to").strip().lower()
        if rel not in MEMORY_LINK_TYPES:
            rel = "related_to"
        try:
            conf = float(item.get("confidence") if item.get("confidence") is not None else 0.7)
        except (TypeError, ValueError):
            conf = 0.7
        out.append(
            {
                "from_index": fi,
                "to_index": ti,
                "relationship": rel,
                "confidence": max(0.0, min(1.0, conf)),
                "reason": str(item.get("reason") or "").strip(),
            }
        )
    return out


class MemoryExtractor:
    """Extract durable MemoryCandidate list from conversation text."""

    def __init__(self, llm: Any | None = None) -> None:
        self._llm = llm

    def _get_llm(self) -> Any:
        if self._llm is not None:
            return self._llm
        return LlmExtractor()

    def extract(
        self,
        conversation: str,
        project: str,
        source: str = "conversation",
    ) -> tuple[list[MemoryCandidate], list[dict[str, Any]], dict[str, Any]]:
        """Return (candidates, rejected, meta)."""
        rejected: list[dict[str, Any]] = []
        meta: dict[str, Any] = {"llm_extracted": False, "rules_used": False, "engine": "none"}
        text = (conversation or "").strip()
        if not text:
            return [], [{"reason": "empty conversation"}], meta
        if contains_secrets(text):
            # Scan whole conversation — if secrets present, reject extract path
            return [], [{"reason": "conversation contains secret-like content"}], {
                **meta,
                "secret_blocked": True,
            }
        # Pure greeting short-circuit
        if _GREETING_ONLY.match(text) or (
            len(text) < 40 and all(_is_pure_noise(u) for u in _split_utterances(text))
        ):
            return [], [{"reason": "non-durable conversation"}], meta

        candidates: list[MemoryCandidate] = []
        if extract_use_llm():
            llm_result = self._get_llm().extract_candidates(
                conversation=text, project=project
            )
            meta["llm_extracted"] = bool(llm_result.get("llm_extracted"))
            meta["llm_model"] = llm_result.get("llm_model")
            if llm_result.get("error"):
                meta["llm_error"] = llm_result["error"]
            for raw in llm_result.get("candidates") or []:
                if not isinstance(raw, dict):
                    continue
                cand = _normalize_candidate_dict(raw, project=project, source=source)
                if cand is None:
                    rejected.append(
                        {
                            "content": str(raw.get("content") or "")[:200],
                            "reason": "rejected after LLM (noise/secret/invalid)",
                        }
                    )
                    continue
                candidates.append(cand)
            if candidates:
                meta["engine"] = "llm"
                meta["provisional_links"] = _normalize_provisional_links(
                    llm_result.get("links") or [],
                    n_candidates=len(candidates),
                )
                return self._dedupe_candidates(candidates), rejected, meta
            # fall through to rules
            meta["engine"] = "llm_fallback_rules"
        else:
            meta["engine"] = "rules"

        meta["rules_used"] = True
        rule_cands, rule_rej = self._extract_rules(text, project, source)
        rejected.extend(rule_rej)
        candidates.extend(rule_cands)
        return self._dedupe_candidates(candidates), rejected, meta

    def _extract_rules(
        self,
        conversation: str,
        project: str,
        source: str,
    ) -> tuple[list[MemoryCandidate], list[dict[str, Any]]]:
        out: list[MemoryCandidate] = []
        rejected: list[dict[str, Any]] = []
        for utt in _split_utterances(conversation):
            if contains_secrets(utt):
                rejected.append({"content": utt[:120], "reason": "secret"})
                continue
            if _is_pure_noise(utt):
                rejected.append({"content": utt[:120], "reason": "non-durable"})
                continue
            matched = False
            for pat, hint, importance, confidence in _CUES:
                if pat.search(utt):
                    category = _guess_category(utt, hint)
                    if category not in DURABLE_CATEGORIES and category != "preference":
                        category = "decision"
                    content = normalize_memory_content(utt)
                    # Prefer declarative form if already a sentence
                    out.append(
                        MemoryCandidate(
                            content=content,
                            project=project,
                            category=category if category in CATEGORIES else "decision",
                            importance=importance,
                            confidence=confidence,
                            source=source,
                            reason=f"rule cue matched: {pat.pattern}",
                        )
                    )
                    matched = True
                    break
            if not matched:
                rejected.append({"content": utt[:120], "reason": "no durable cue"})
        return out, rejected

    def _dedupe_candidates(
        self, candidates: list[MemoryCandidate]
    ) -> list[MemoryCandidate]:
        seen: set[str] = set()
        unique: list[MemoryCandidate] = []
        for c in candidates:
            key = normalize_memory_content(c.content).lower()
            if key in seen:
                continue
            seen.add(key)
            unique.append(c)
        return unique
