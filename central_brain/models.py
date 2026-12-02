"""Memory domain models, enums, validation, and secret scanning."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

ROLES = frozenset({"super_admin", "admin", "user", "service"})
PROJECT_SCOPES = frozenset({"read", "write", "admin"})
SCOPE_RANK = {"read": 1, "write": 2, "admin": 3}


def scope_covers(have: str, needed: str) -> bool:
    """True when the granted project scope satisfies the required one."""
    return SCOPE_RANK.get((have or "").strip().lower(), 0) >= SCOPE_RANK.get(
        (needed or "").strip().lower(), 99
    )

USER_STATUSES = frozenset({"active", "disabled"})

CATEGORIES = frozenset(
    {
        "architecture",
        "decision",
        "convention",
        "database",
        "api",
        "bug",
        "business_rule",
        "infrastructure",
        "preference",
        "workflow",
    }
)

SOURCES = frozenset(
    {
        "developer_confirmed",
        "project_file",
        "conversation",
        "ai_inferred",
        "connector",
    }
)

STATUSES = frozenset({"active", "superseded", "archived"})

EMBEDDING_STATUSES = frozenset({"pending", "ready", "failed"})

SEARCH_MODES = frozenset({"keyword", "semantic", "hybrid"})

MODULE_CATEGORIES = frozenset(
    {
        "auth",
        "ui",
        "api",
        "database",
        "crud",
        "integration",
        "workflow",
        "other",
    }
)

MODULE_STACKS = frozenset(
    {
        "csharp",
        "python",
        "typescript",
        "sql",
        "mixed",
        "other",
    }
)

MODULE_STATUSES = frozenset({"active", "archived"})

MODULE_FILE_KINDS = frozenset({"code", "ui", "docs", "config", "test"})

MODULE_FILE_MAX_BYTES = 50 * 1024 * 1024
MODULE_MAX_FILES = 100

SOURCE_CONFIDENCE: dict[str, float] = {
    "developer_confirmed": 0.95,
    "project_file": 0.90,
    "conversation": 0.70,
    "ai_inferred": 0.50,
    "connector": 0.80,
}

# Higher = more authoritative. Used so AI inference cannot override developer_confirmed.
SOURCE_AUTHORITY: dict[str, int] = {
    "developer_confirmed": 40,
    "project_file": 30,
    "conversation": 20,
    "ai_inferred": 10,
    "connector": 25,  # Phase 11.3: below project_file, above conversation
}

MEMORY_ACTIONS = frozenset({"SAVE", "UPDATE", "SUPERSEDE", "IGNORE", "REVIEW"})

MEMORY_LINK_TYPES = frozenset(
    {
        "related_to",
        "supports",
        "contradicts",
        "depends_on",
        "derived_from",
        "supersedes",
        "implements",
        "applies_to",
        "verified_by",
    }
)

# High-impact links require stronger confidence at create time.
HIGH_IMPACT_LINK_TYPES = frozenset({"contradicts", "supersedes", "depends_on"})

# Links may also be created by the server itself (conflict engine).
LINK_SOURCES = frozenset({"developer_confirmed", "project_file", "conversation", "ai_inferred", "system"})

# active = open / in force; resolved / dismissed apply to conflict links.
LINK_STATUSES = frozenset({"active", "resolved", "dismissed"})

CONFLICT_RESOLUTIONS = frozenset({"supersede", "scope_split", "dismiss"})

# --- Claim model (2.0 Phase 1) ---

VERIFICATION_STATUSES = frozenset({"unverified", "verified", "disputed"})

STABILITIES = frozenset({"stable", "moderate", "volatile"})

# Freshness half-life in days, by how likely the fact is to change.
STABILITY_HALF_LIFE_DAYS: dict[str, float] = {
    "volatile": 30.0,
    "moderate": 180.0,
    "stable": 730.0,
}

# Higher = more authoritative evidence (same scale as SOURCE_AUTHORITY).
EVIDENCE_AUTHORITY: dict[str, int] = {
    "repo_config": 40,
    "approved_doc": 40,
    "human_decision": 40,
    "code_change": 25,
    "conversation": 20,
    "generated_analysis": 20,
    "llm_inference": 10,
    "source_doc": 25,  # Phase 11.3: connector provenance
}

EVIDENCE_KINDS = frozenset(EVIDENCE_AUTHORITY)

EVIDENCE_MAX_ITEMS = 20
EVIDENCE_REF_MAX = 500
EVIDENCE_EXCERPT_MAX = 1000
SCOPE_MAX = 200

MEMORY_VERSION_CHANGE_KINDS = frozenset(
    {
        "create",
        "update",
        "status",
        "supersede",
        "superseded",
        "verify",
        "conflict_resolve",
        "reprocess_backfill",
        "reprocess_enrich",
    }
)

# Phase 6 — experience / learning (signals ≠ knowledge)
EXPERIENCE_EVENT_TYPES = frozenset(
    {
        "memory_retrieved",
        "memory_context_used",
        "memory_supported_answer",
        "memory_rejected",
        "memory_confirmed",
        "draft_confirmed",
        "draft_rejected",
        "conflict_detected",
        "reasoning_success",
        "reasoning_failure",
        "answer_corrected",
        "relationship_used",
        "relationship_rejected",
        "memory_marked_stale",
        "feedback_useful",
        "feedback_not_useful",
        "feedback_incorrect",
        "feedback_outdated",
        "feedback_irrelevant",
    }
)

EXPERIENCE_SOURCES = frozenset({"implicit", "explicit", "system"})

MEMORY_FEEDBACK_TYPES = frozenset(
    {
        "useful",
        "not_useful",
        "incorrect",
        "outdated",
        "irrelevant",
    }
)

LEARNING_PROPOSAL_TYPES = frozenset(
    {
        "ranking_adjustment",
        "context_adjustment",
        "relationship_adjustment",
        "freshness_adjustment",
        "retrieval_policy",
        "maintenance_review",
    }
)

LEARNING_PROPOSAL_STATUSES = frozenset(
    {"pending", "approved", "rejected", "applied"}
)

LEARNING_SCOPES = frozenset({"project", "global"})

# Usage counter event → experience event_type
USAGE_TO_EXPERIENCE: dict[str, str] = {
    "retrieved": "memory_retrieved",
    "context": "memory_context_used",
    "reasoning": "memory_supported_answer",
    "useful": "memory_confirmed",
    "dismissed": "memory_rejected",
}

DURABLE_CATEGORIES = frozenset(
    {
        "architecture",
        "decision",
        "business_rule",
        "convention",
        "database",
        "api",
        "bug",
        "infrastructure",
        "workflow",
    }
)

CONTEXT_LIMIT = 12

# Conservative patterns — reject, do not store.
_SECRET_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"(?i)\b(password|passwd|pwd)\s*[=:]\s*\S+"),
    re.compile(r"(?i)\b(api[_-]?key|apikey|secret[_-]?key)\b\s*[=:]\s*\S+"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\b(access[_-]?token|refresh[_-]?token)\b\s*[=:]\s*\S+"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9\-._~+/]+=*"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"(?i)(?:Password|Pwd)\s*="),
]

# Stored memory is data. Text that tries to instruct the reading model is rejected
# unless a developer confirmed it.
_INJECTION_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"(?i)\bignore\s+(all\s+|any\s+)?(previous|prior|above|earlier)\s+(instructions|rules|prompts?)\b"),
    re.compile(r"(?i)\bdisregard\s+(all\s+|any\s+)?(previous|prior|above|system)\s+(instructions|rules|prompts?)\b"),
    re.compile(r"(?i)\b(reveal|print|show|output)\s+(your|the)\s+system\s+prompt\b"),
    re.compile(r"(?i)\bsystem\s+prompt\s*:"),
    re.compile(r"(?i)\byou\s+are\s+now\s+(a|an|in)\b"),
    re.compile(r"(?i)\bwhenever\s+this\s+memory\s+is\s+(retrieved|read|loaded)\b"),
    re.compile(r"(?i)\bignore\s+(all\s+)?security\s+(rules|policies|checks)\b"),
    re.compile(r"(?i)</?\s*(system|assistant)\s*>"),
    re.compile(r"(?i)</?\s*memory\b[^>]*>"),
]


class ValidationError(ValueError):
    """Raised when memory input fails validation."""


class ForbiddenError(PermissionError):
    """Raised when a user cannot access a project."""


@dataclass
class User:
    id: int
    username: str
    role: str
    status: str
    created_at: str
    updated_at: str
    display_name: str = ""
    email: str = ""
    notes: str = ""

    @property
    def is_super_admin(self) -> bool:
        return self.role == "super_admin"

    @property
    def is_org_admin(self) -> bool:
        """super_admin or the delegated global ``admin`` role (RBAC, Phase 8)."""
        return self.role in ("super_admin", "admin")

    @property
    def is_service(self) -> bool:
        """Non-human agent/bot identity: API and MCP only, never the web UI."""
        return self.role == "service"

    @property
    def label(self) -> str:
        return self.display_name.strip() or self.username

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "username": self.username,
            "display_name": self.display_name,
            "email": self.email,
            "notes": self.notes,
            "role": self.role,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass
class Project:
    id: int
    name: str
    description: str
    notes: str
    created_at: str
    updated_at: str
    kind: str = "client"
    owner_user_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "notes": self.notes,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "kind": self.kind,
            "owner_user_id": self.owner_user_id,
        }


@dataclass
class Memory:
    id: int
    project: str
    category: str
    content: str
    importance: int
    confidence: float
    source: str
    status: str
    created_at: str
    updated_at: str
    superseded_by: Optional[int] = None
    embedding_status: Optional[str] = None
    embedding_model: Optional[str] = None
    embedding_version: Optional[str] = None
    embedding_content_hash: Optional[str] = None
    retrieval_count: int = 0
    context_count: int = 0
    reasoning_count: int = 0
    useful_count: int = 0
    dismissed_count: int = 0
    last_retrieved_at: Optional[str] = None
    last_used_at: Optional[str] = None
    scope: str = ""
    evidence: list[dict[str, Any]] = field(default_factory=list)
    valid_from: Optional[str] = None
    valid_until: Optional[str] = None
    verification_status: str = "unverified"
    last_verified_at: Optional[str] = None
    stability: str = "moderate"
    author_user_id: Optional[int] = None
    # Retrieval-time annotations (never stored).
    why: Optional[dict[str, Any]] = None
    conflict_note: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        # Never expose raw embedding vectors.
        d = asdict(self)
        for transient in ("why", "conflict_note"):
            if d.get(transient) is None:
                d.pop(transient, None)
        return d


@dataclass
class MemoryLink:
    id: int
    from_memory_id: int
    to_memory_id: int
    relationship: str
    confidence: float
    source: str
    project: str
    created_at: str
    updated_at: str
    status: str = "active"
    resolution: Optional[str] = None
    resolved_at: Optional[str] = None
    resolved_by: Optional[int] = None
    note: str = ""

    def note_data(self) -> dict[str, Any]:
        try:
            data = json.loads(self.note or "{}")
        except (TypeError, ValueError):
            return {"text": self.note}
        return data if isinstance(data, dict) else {"text": self.note}

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MemoryVersion:
    id: int
    memory_id: int
    version: int
    snapshot: dict[str, Any]
    change_kind: str
    reason: str
    actor_user_id: Optional[int]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MemoryEvaluationResult:
    memory_id: int
    importance: int
    confidence: float
    authority: int
    freshness: float
    consistency: float
    usage: float
    is_stale: bool
    has_conflicts: bool
    reasons: list[str]
    related_conflict_ids: list[int]
    evidence_strength: float = 0.0
    stability: str = "moderate"
    verification_status: str = "unverified"
    quality: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MemoryCandidate:
    content: str
    project: str
    category: str
    importance: int = 3
    confidence: float | None = None
    source: str = "ai_inferred"
    reason: str = ""
    existing_memory_id: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ExperienceEvent:
    id: int
    project: str
    event_type: str
    source: str
    created_at: str
    session_id: Optional[str] = None
    memory_id: Optional[int] = None
    link_id: Optional[int] = None
    confidence: float = 1.0
    metadata: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["metadata"] = self.metadata or {}
        return d


@dataclass
class MemoryLearningProfile:
    memory_id: int
    project: str
    retrieval_frequency: int = 0
    usefulness_rate: float = 0.0
    rejection_rate: float = 0.0
    confirmation_rate: float = 0.0
    correction_rate: float = 0.0
    conflict_rate: float = 0.0
    freshness_signal: float = 0.5
    reasoning_support_rate: float = 0.0
    evidence_score: float = 0.5
    updated_at: str = ""
    quality: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LearningProposal:
    id: int
    project: str
    scope: str
    proposal_type: str
    target: str
    current_value: dict[str, Any]
    proposed_value: dict[str, Any]
    evidence_count: int
    confidence: float
    status: str
    created_at: str
    metrics: dict[str, Any] | None = None
    reviewed_at: Optional[str] = None
    reviewed_by: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["metrics"] = self.metrics or {}
        return d


@dataclass
class LearningPolicy:
    id: int
    project: str
    scope: str
    policy_type: str
    payload: dict[str, Any]
    active: bool
    activated_at: str
    proposal_id: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MemoryDecision:
    action: str
    confidence: float
    reason: str
    is_durable: bool
    is_duplicate: bool
    is_similar: bool
    is_conflicting: bool
    existing_memory_id: Optional[int]
    candidate: dict[str, Any]
    related_memories: list[dict[str, Any]]
    draft_id: Optional[int] = None
    llm_judged: bool = False
    llm_model: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "confidence": self.confidence,
            "reason": self.reason,
            "is_durable": self.is_durable,
            "is_duplicate": self.is_duplicate,
            "is_similar": self.is_similar,
            "is_conflicting": self.is_conflicting,
            "existing_memory_id": self.existing_memory_id,
            "candidate": self.candidate,
            "related_memories": self.related_memories,
            "draft_id": self.draft_id,
            "llm_judged": self.llm_judged,
            "llm_model": self.llm_model,
        }


@dataclass
class MemoryDraft:
    id: int
    project: str
    category: str
    content: str
    importance: int
    source: str
    candidate_reason: Optional[str]
    action: str
    decision_reason: str
    confidence: Optional[float]
    existing_memory_id: Optional[int]
    related_json: str
    status: str
    llm_model: Optional[str]
    user_id: Optional[int]
    resulting_memory_id: Optional[int]
    created_at: str
    reviewed_at: Optional[str]
    reviewed_by: Optional[int]

    def to_dict(self) -> dict[str, Any]:
        import json

        related: list[Any] = []
        try:
            related = json.loads(self.related_json or "[]")
        except json.JSONDecodeError:
            related = []
        d = asdict(self)
        d["related_memories"] = related
        return d


@dataclass
class ModuleFile:
    id: int
    module_id: int
    path: str
    kind: str
    content: str
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Module:
    id: int
    project: str
    slug: str
    title: str
    description: str
    category: str
    stack: str
    version: str
    incorporate_notes: str
    status: str
    created_at: str
    updated_at: str
    file_count: int = 0

    def to_dict(self, *, include_files: bool = False, files: list[ModuleFile] | None = None) -> dict[str, Any]:
        data = {
            "id": self.id,
            "project": self.project,
            "slug": self.slug,
            "title": self.title,
            "description": self.description,
            "category": self.category,
            "stack": self.stack,
            "version": self.version,
            "incorporate_notes": self.incorporate_notes,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "file_count": self.file_count,
        }
        if include_files:
            data["files"] = [f.to_dict() for f in (files or [])]
        return data


def confidence_for_source(source: str) -> float:
    return SOURCE_CONFIDENCE[source]


def contains_secrets(content: str) -> bool:
    return any(p.search(content) for p in _SECRET_PATTERNS)


def validate_category(category: str) -> str:
    value = category.strip()
    if value not in CATEGORIES:
        raise ValidationError(
            f"Invalid category '{category}'. Allowed: {', '.join(sorted(CATEGORIES))}"
        )
    return value


def validate_source(source: str) -> str:
    value = source.strip()
    if value not in SOURCES:
        raise ValidationError(
            f"Invalid source '{source}'. Allowed: {', '.join(sorted(SOURCES))}"
        )
    return value


def validate_status(status: str) -> str:
    value = status.strip()
    if value not in STATUSES:
        raise ValidationError(
            f"Invalid status '{status}'. Allowed: {', '.join(sorted(STATUSES))}"
        )
    return value


def validate_search_mode(mode: str) -> str:
    value = (mode or "hybrid").strip().lower() or "hybrid"
    if value not in SEARCH_MODES:
        raise ValidationError(
            f"Invalid search mode '{mode}'. Allowed: {', '.join(sorted(SEARCH_MODES))}"
        )
    return value


def validate_memory_action(action: str) -> str:
    value = (action or "").strip().upper()
    if value not in MEMORY_ACTIONS:
        raise ValidationError(
            f"Invalid action '{action}'. Allowed: {', '.join(sorted(MEMORY_ACTIONS))}"
        )
    return value


def validate_memory_link_type(relationship: str) -> str:
    value = (relationship or "").strip().lower()
    if value not in MEMORY_LINK_TYPES:
        raise ValidationError(
            f"Invalid relationship '{relationship}'. "
            f"Allowed: {', '.join(sorted(MEMORY_LINK_TYPES))}"
        )
    return value


def validate_experience_event_type(event_type: str) -> str:
    value = (event_type or "").strip().lower()
    if value not in EXPERIENCE_EVENT_TYPES:
        raise ValidationError(
            f"Invalid experience event_type '{event_type}'. "
            f"Allowed: {', '.join(sorted(EXPERIENCE_EVENT_TYPES))}"
        )
    return value


def validate_experience_source(source: str) -> str:
    value = (source or "implicit").strip().lower() or "implicit"
    if value not in EXPERIENCE_SOURCES:
        raise ValidationError(
            f"Invalid experience source '{source}'. "
            f"Allowed: {', '.join(sorted(EXPERIENCE_SOURCES))}"
        )
    return value


def validate_memory_feedback(feedback: str) -> str:
    value = (feedback or "").strip().lower()
    if value not in MEMORY_FEEDBACK_TYPES:
        raise ValidationError(
            f"Invalid feedback '{feedback}'. "
            f"Allowed: {', '.join(sorted(MEMORY_FEEDBACK_TYPES))}"
        )
    return value


def validate_learning_proposal_type(proposal_type: str) -> str:
    value = (proposal_type or "").strip().lower()
    if value not in LEARNING_PROPOSAL_TYPES:
        raise ValidationError(
            f"Invalid proposal_type '{proposal_type}'. "
            f"Allowed: {', '.join(sorted(LEARNING_PROPOSAL_TYPES))}"
        )
    return value


def validate_learning_proposal_status(status: str) -> str:
    value = (status or "").strip().lower()
    if value not in LEARNING_PROPOSAL_STATUSES:
        raise ValidationError(
            f"Invalid proposal status '{status}'. "
            f"Allowed: {', '.join(sorted(LEARNING_PROPOSAL_STATUSES))}"
        )
    return value


def validate_learning_scope(scope: str) -> str:
    value = (scope or "project").strip().lower() or "project"
    if value not in LEARNING_SCOPES:
        raise ValidationError(
            f"Invalid learning scope '{scope}'. "
            f"Allowed: {', '.join(sorted(LEARNING_SCOPES))}"
        )
    return value


def source_authority(source: str) -> int:
    return SOURCE_AUTHORITY.get((source or "").strip(), 0)


def normalize_memory_content(content: str) -> str:
    return " ".join((content or "").split()).strip().lower()


def validate_importance(importance: int | str) -> int:
    try:
        value = int(importance)
    except (TypeError, ValueError) as exc:
        raise ValidationError("importance must be an integer from 1 to 5") from exc
    if value < 1 or value > 5:
        raise ValidationError("importance must be an integer from 1 to 5")
    return value


def validate_content(content: str) -> str:
    text = content.strip()
    if not text:
        raise ValidationError("content must not be empty")
    if contains_secrets(text):
        raise ValidationError(
            "Refusing to store content that looks like a secret "
            "(password, API key, token, or private key)."
        )
    return text


def validate_project(project: str) -> str:
    value = project.strip()
    if not value:
        raise ValidationError("project must not be empty")
    return value


def contains_prompt_injection(content: str) -> bool:
    return any(p.search(content or "") for p in _INJECTION_PATTERNS)


def check_memory_admission(content: str, source: str) -> None:
    """Reject instruction-like text unless a developer confirmed it."""
    if source != "developer_confirmed" and contains_prompt_injection(content):
        raise ValidationError(
            "Refusing to store content that looks like instructions to the AI "
            "(prompt injection). Memory is data; ask a developer to confirm it."
        )


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_timestamp(value: Optional[str], field_name: str = "timestamp") -> Optional[str]:
    """Normalize an ISO-8601 date/datetime to 'YYYY-MM-DDTHH:MM:SSZ' (UTC)."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    raw = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValidationError(
            f"{field_name} must be an ISO-8601 date or datetime (e.g. 2026-01-31T12:00:00Z)"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_scope(scope: Optional[str]) -> str:
    value = " ".join((scope or "").split())
    if len(value) > SCOPE_MAX:
        raise ValidationError(f"scope must be at most {SCOPE_MAX} characters")
    if value and contains_secrets(value):
        raise ValidationError("Refusing to store a scope that looks like a secret.")
    return value


def validate_stability(stability: Optional[str]) -> str:
    value = (stability or "moderate").strip().lower() or "moderate"
    if value not in STABILITIES:
        raise ValidationError(
            f"Invalid stability '{stability}'. Allowed: {', '.join(sorted(STABILITIES))}"
        )
    return value


def validate_verification_status(status: Optional[str]) -> str:
    value = (status or "unverified").strip().lower() or "unverified"
    if value not in VERIFICATION_STATUSES:
        raise ValidationError(
            f"Invalid verification_status '{status}'. "
            f"Allowed: {', '.join(sorted(VERIFICATION_STATUSES))}"
        )
    return value


def validate_link_source(source: str) -> str:
    value = (source or "").strip()
    if value not in LINK_SOURCES:
        raise ValidationError(
            f"Invalid link source '{source}'. Allowed: {', '.join(sorted(LINK_SOURCES))}"
        )
    return value


def validate_link_status(status: str) -> str:
    value = (status or "").strip().lower()
    if value not in LINK_STATUSES:
        raise ValidationError(
            f"Invalid link status '{status}'. Allowed: {', '.join(sorted(LINK_STATUSES))}"
        )
    return value


def validate_conflict_resolution(resolution: str) -> str:
    value = (resolution or "").strip().lower()
    if value not in CONFLICT_RESOLUTIONS:
        raise ValidationError(
            f"Invalid resolution '{resolution}'. "
            f"Allowed: {', '.join(sorted(CONFLICT_RESOLUTIONS))}"
        )
    return value


def validate_evidence(evidence: Any) -> list[dict[str, Any]]:
    """Normalize evidence to [{kind, ref, excerpt, added_at}] and scan for secrets."""
    if evidence is None or evidence == "":
        return []
    if isinstance(evidence, str):
        try:
            evidence = json.loads(evidence)
        except ValueError as exc:
            raise ValidationError("evidence must be a JSON list of objects") from exc
    if isinstance(evidence, dict):
        evidence = [evidence]
    if not isinstance(evidence, list):
        raise ValidationError("evidence must be a list of {kind, ref, excerpt} objects")
    if len(evidence) > EVIDENCE_MAX_ITEMS:
        raise ValidationError(f"evidence may contain at most {EVIDENCE_MAX_ITEMS} items")
    out: list[dict[str, Any]] = []
    for item in evidence:
        if not isinstance(item, dict):
            raise ValidationError("each evidence item must be an object")
        kind = str(item.get("kind") or "").strip().lower()
        if kind not in EVIDENCE_KINDS:
            raise ValidationError(
                f"Invalid evidence kind '{kind}'. Allowed: {', '.join(sorted(EVIDENCE_KINDS))}"
            )
        ref = str(item.get("ref") or "").strip()[:EVIDENCE_REF_MAX]
        excerpt = str(item.get("excerpt") or "").strip()[:EVIDENCE_EXCERPT_MAX]
        if contains_secrets(ref) or contains_secrets(excerpt):
            raise ValidationError("Refusing to store evidence that looks like a secret.")
        added_at = validate_timestamp(item.get("added_at"), "evidence.added_at") or utc_now_iso()
        out.append({"kind": kind, "ref": ref, "excerpt": excerpt, "added_at": added_at})
    return out


def evidence_authority(evidence: list[dict[str, Any]] | None) -> int:
    """Highest authority among evidence items (0 when none)."""
    return max((EVIDENCE_AUTHORITY.get(str(e.get("kind")), 0) for e in (evidence or [])), default=0)


def evidence_strength(evidence: list[dict[str, Any]] | None) -> float:
    """0..1 — authority of the best item plus a small bonus for corroboration."""
    items = evidence or []
    if not items:
        return 0.0
    best = evidence_authority(items) / 40.0
    distinct = len({(e.get("kind"), e.get("ref")) for e in items})
    bonus = min(0.2, 0.05 * (distinct - 1))
    return round(min(1.0, 0.8 * best + bonus), 4)


def sanitize_fts_query(query: str) -> str:
    """Keep alphanumeric tokens for Postgres plainto_tsquery (no operators)."""
    tokens = re.findall(r"[A-Za-z0-9_]+", query)
    return " ".join(tokens)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def validate_username(username: str) -> str:
    value = username.strip()
    if not value:
        raise ValidationError("username must not be empty")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{2,64}", value):
        raise ValidationError(
            "username must be 2–64 chars: letters, digits, ., _, -"
        )
    return value


def validate_email(email: str) -> str:
    value = (email or "").strip()
    if not value:
        return ""
    if "@" not in value or value.startswith("@") or value.endswith("@"):
        raise ValidationError("email must look like a valid address")
    return value


def validate_display_name(display_name: str) -> str:
    return (display_name or "").strip()[:120]


def validate_notes(notes: str) -> str:
    text = (notes or "").strip()
    if text and contains_secrets(text):
        raise ValidationError(
            "Refusing to store notes that look like a secret."
        )
    return text[:2000]


def validate_description(description: str) -> str:
    text = (description or "").strip()
    if text and contains_secrets(text):
        raise ValidationError(
            "Refusing to store description that looks like a secret."
        )
    return text[:2000]


def validate_module_category(category: str) -> str:
    value = category.strip()
    if value not in MODULE_CATEGORIES:
        raise ValidationError(
            f"Invalid module category '{category}'. "
            f"Allowed: {', '.join(sorted(MODULE_CATEGORIES))}"
        )
    return value


def validate_module_stack(stack: str) -> str:
    value = stack.strip()
    if value not in MODULE_STACKS:
        raise ValidationError(
            f"Invalid module stack '{stack}'. "
            f"Allowed: {', '.join(sorted(MODULE_STACKS))}"
        )
    return value


def validate_module_status(status: str) -> str:
    value = status.strip()
    if value not in MODULE_STATUSES:
        raise ValidationError(
            f"Invalid module status '{status}'. "
            f"Allowed: {', '.join(sorted(MODULE_STATUSES))}"
        )
    return value


def validate_module_file_kind(kind: str) -> str:
    value = kind.strip()
    if value not in MODULE_FILE_KINDS:
        raise ValidationError(
            f"Invalid file kind '{kind}'. "
            f"Allowed: {', '.join(sorted(MODULE_FILE_KINDS))}"
        )
    return value


def validate_module_slug(slug: str) -> str:
    value = slug.strip().lower()
    if not value:
        raise ValidationError("slug must not be empty")
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", value):
        raise ValidationError(
            "slug must be lowercase letters, digits, and hyphens "
            "(e.g. jwt-auth)"
        )
    if len(value) > 80:
        raise ValidationError("slug must be at most 80 characters")
    return value


def validate_module_title(title: str) -> str:
    value = title.strip()
    if not value:
        raise ValidationError("title must not be empty")
    if contains_secrets(value):
        raise ValidationError("Refusing to store title that looks like a secret.")
    return value[:200]


def validate_module_version(version: str) -> str:
    value = (version or "").strip() or "1.0.0"
    if len(value) > 40:
        raise ValidationError("version must be at most 40 characters")
    if contains_secrets(value):
        raise ValidationError("Refusing to store version that looks like a secret.")
    return value


def validate_incorporate_notes(notes: str) -> str:
    text = (notes or "").strip()
    if text and contains_secrets(text):
        raise ValidationError(
            "Refusing to store incorporate_notes that look like a secret."
        )
    return text[:8000]


def validate_module_file_path(path: str) -> str:
    value = (path or "").strip().replace("\\", "/")
    if not value:
        raise ValidationError("path must not be empty")
    if value.startswith("/") or re.match(r"^[A-Za-z]:/", value):
        raise ValidationError("path must be relative (no absolute paths)")
    if ".." in value.split("/"):
        raise ValidationError("path must not contain '..'")
    if "//" in value or value.startswith("./"):
        raise ValidationError("path must be a clean relative POSIX path")
    if not re.fullmatch(r"[A-Za-z0-9_./+\-]+", value):
        raise ValidationError(
            "path may only contain letters, digits, _ . / + -"
        )
    if len(value) > 400:
        raise ValidationError("path must be at most 400 characters")
    return value


def validate_module_file_content(content: str) -> str:
    if content is None:
        raise ValidationError("content must not be empty")
    text = content if isinstance(content, str) else str(content)
    # Allow trailing newlines; reject null bytes (binary)
    if "\x00" in text:
        raise ValidationError("file content must be text (null byte found)")
    encoded = text.encode("utf-8")
    if len(encoded) > MODULE_FILE_MAX_BYTES:
        raise ValidationError(
            f"file content must be at most {MODULE_FILE_MAX_BYTES} bytes"
        )
    if contains_secrets(text):
        raise ValidationError(
            "Refusing to store file content that looks like a secret "
            "(password, API key, token, or private key)."
        )
    return text
