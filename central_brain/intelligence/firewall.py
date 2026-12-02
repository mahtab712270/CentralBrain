"""Memory Firewall (Phase 13.3): one named admission pipeline for new memories.

Stages, in order (each returns pass / warn / review / block with a short reason; no content is logged):

1. ``secret``        passwords, keys, tokens, connection strings          -> block
2. ``sensitive``     personal data (email, card, IBAN, national id, phone) and instruction-like text (prompt
                     injection)                                           -> review (injection: block unless the
                                                                             source is developer_confirmed)
3. ``normalize``     whitespace, empty, length                            -> block when empty / too long
4. ``duplicate``     exact (normalized) duplicate of an active memory     -> block; near duplicate -> review
5. ``contradiction`` close memories with conflict cues (versions, years, "no longer", "instead of")
                                                                          -> warn (the normal conflict flow runs
                                                                             after the write)
6. ``scope``         space exists, caller may write, valid category/scope -> block
7. ``evidence``      evidence items valid; inferred claims without evidence -> warn
8. ``quality``       length, specificity, durability                      -> review when low
9. ``approval``      policy: bot draft policy, or any ``review`` on a non-human source -> draft

Outcome: ``admit`` (save live), ``draft`` (a person confirms), or ``reject``.

``CENTRALBRAIN_FIREWALL``: ``enforce`` (default) applies the outcome; ``report`` only reports (old behaviour:
the hard refusals that already existed - secrets, prompt injection - still apply in db.save).
"""

from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

from central_brain.models import (
    CATEGORIES,
    ForbiddenError,
    ValidationError,
    contains_prompt_injection,
    normalize_memory_content,
    validate_evidence,
)

if TYPE_CHECKING:
    from central_brain.db.database import Database
    from central_brain.models import User

STAGES = ("secret", "sensitive", "normalize", "duplicate", "contradiction", "scope", "evidence", "quality",
          "approval")
HUMAN_SOURCES = frozenset({"developer_confirmed", "project_file"})
MAX_CONTENT = 8000
_PHONE = re.compile(r"(?<!\d)(?:\+?880|0)1[3-9]\d{8}(?!\d)|(?<!\d)\+\d{1,3}[ -]?\d{3,4}[ -]?\d{3,4}[ -]?\d{3,4}(?!\d)")
# 3.9.0: plain-language secrets ("the SMTP password is Xk9#pLq2vR7") that the key=value detectors miss.
_SAID_SECRET = re.compile(
    r"(?i)\b(password|passwd|pwd|passphrase|secret|api[ _-]?key|access[ _-]?key|token|pin)\b[^.\n]{0,20}?"
    r"\b(is|was|=|:|set to)\s*[\"'`]?(?P<v>[^\s\"'`]{6,})")


def _said_secret(text: str) -> bool:
    for m in _SAID_SECRET.finditer(text or ""):
        v = m.group("v").rstrip(".,;)")
        classes = sum(bool(re.search(p, v)) for p in (r"[a-z]", r"[A-Z]", r"\d", r"[^A-Za-z0-9]"))
        if len(v) >= 6 and classes >= 3 and not v.startswith(("<", "{", "$")):
            return True
    return False


_VAGUE = re.compile(r"(?i)^(ok|okay|yes|no|thanks|thank you|done|fixed|todo|test|asdf|lorem ipsum)[.! ]*$")


def mode() -> str:
    raw = (os.environ.get("CENTRALBRAIN_FIREWALL") or "enforce").strip().lower()
    return raw if raw in ("enforce", "report") else "enforce"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


@dataclass
class Stage:
    name: str
    verdict: str = "pass"  # pass | warn | review | block
    reason: str = ""
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class Admission:
    outcome: str  # admit | draft | reject
    mode: str
    stages: list[Stage]
    content: str
    quality: float = 0.0
    duplicate_of: int | None = None
    related: list[int] = field(default_factory=list)

    @property
    def reasons(self) -> list[str]:
        return [f"{s.name}: {s.reason}" for s in self.stages if s.verdict in ("review", "block") and s.reason]

    def to_dict(self) -> dict[str, Any]:
        return {"outcome": self.outcome, "mode": self.mode, "quality": round(self.quality, 3),
                "duplicate_of": self.duplicate_of, "related": self.related, "reasons": self.reasons,
                "stages": [asdict(s) for s in self.stages]}


def quality_score(content: str, category: str) -> tuple[float, list[str]]:
    """0..1 heuristic: length, specificity (names, numbers, paths), durability wording."""
    from central_brain.intelligence.memory import _is_durable

    text = " ".join(content.split())
    notes: list[str] = []
    score = 0.0
    n = len(text)
    score += 0.35 if n >= 40 else (0.2 if n >= 20 else 0.0)
    if n < 20:
        notes.append("very short")
    words = re.findall(r"[A-Za-z][\w.+#-]*", text)
    specific = sum(1 for w in words if any(c.isupper() for c in w[1:]) or w[:1].isupper() or "." in w or "_" in w)
    specific += len(re.findall(r"\d", text)) > 0
    score += min(0.35, 0.07 * specific)
    if specific == 0:
        notes.append("nothing specific (no names, numbers or paths)")
    durable, why = _is_durable(category, text)
    score += 0.3 if durable else 0.0
    if not durable:
        notes.append(why)
    if _VAGUE.match(text):
        score = min(score, 0.1)
        notes.append("filler text")
    return min(1.0, score), notes


def admit(
    db: Database,
    *,
    project: str,
    category: str,
    content: str,
    source: str = "ai_inferred",
    user: User | None = None,
    scope: str = "",
    evidence: list[dict[str, Any]] | None = None,
    check_related: bool = True,
) -> Admission:
    from central_brain.capabilities.connectors.scrub import looks_secret, redact_pii

    m = mode()
    stages: list[Stage] = []
    text = " ".join((content or "").split()).strip() if "\n" not in (content or "") else (content or "").strip()

    # 1. secret
    st = Stage("secret")
    if looks_secret(content or "") or _said_secret(content or ""):
        st.verdict, st.reason = "block", "looks like a password, key, token or connection string"
    stages.append(st)

    # 2. sensitive
    st = Stage("sensitive")
    _masked, pii = redact_pii(content or "")
    phones = len(_PHONE.findall(content or ""))
    if phones:
        pii = {**pii, "phone": pii.get("phone", 0) + phones}
    if contains_prompt_injection(content or "") and source != "developer_confirmed":
        st.verdict, st.reason = "block", "reads like instructions to the AI (prompt injection)"
    elif pii:
        st.verdict, st.reason, st.data = "review", "personal data: " + ", ".join(sorted(pii)), {"pii": pii}
    stages.append(st)

    # 3. normalize
    st = Stage("normalize")
    if not text:
        st.verdict, st.reason = "block", "empty"
    elif len(text) > MAX_CONTENT:
        st.verdict, st.reason = "block", f"too long ({len(text)} > {MAX_CONTENT} characters)"
    elif text != (content or ""):
        st.reason = "whitespace normalized"
    stages.append(st)

    # 6 (early). scope - needed before reading the space for duplicates
    sc = Stage("scope")
    try:
        if category not in CATEGORIES:
            raise ValidationError(f"unknown category '{category}'")
        if not project.strip():
            raise ValidationError("space must not be empty")
        if user is not None:
            db.require_project_access(user, project, "write")
        elif db.get_project_by_name(project) is None:
            raise ValidationError(f"unknown space '{project}'")
        if scope and len(scope) > 200:
            raise ValidationError("scope is too long")
    except ForbiddenError as exc:
        sc.verdict, sc.reason, sc.data = "block", str(exc)[:200], {"forbidden": True}
    except (ValidationError, KeyError) as exc:
        sc.verdict, sc.reason = "block", str(exc)[:200]

    # 4. duplicate / 5. contradiction
    dup = Stage("duplicate")
    con = Stage("contradiction")
    duplicate_of: int | None = None
    related: list[int] = []
    if text and sc.verdict != "block":
        norm = normalize_memory_content(text)
        with db.connect() as conn:
            row = conn.execute(
                "SELECT id FROM memories WHERE project = %s AND status = 'active' AND "
                "lower(regexp_replace(btrim(content), '\\s+', ' ', 'g')) = %s ORDER BY id LIMIT 1",
                (project, norm),
            ).fetchone()
        if row:
            duplicate_of = int(row["id"])
            dup.verdict, dup.reason = "block", f"same as M-{duplicate_of}"
        elif check_related:
            try:
                near = db.search(text[:1000], project=project, limit=5, user=user, mode="semantic")
            except Exception:  # noqa: BLE001 - embeddings down: skip the near checks, never block on it
                near = []
            from central_brain.intelligence.memory import _has_conflict_cues

            dup_sim = _env_float("MEMORY_DUPLICATE_THRESHOLD", 0.95)
            close_sim = _env_float("CENTRALBRAIN_FIREWALL_RELATED_SIM", 0.80)
            for mem in near:
                sim = float((mem.why or {}).get("semantic_similarity") or 0.0)
                if sim >= dup_sim and dup.verdict == "pass":
                    dup.verdict, dup.reason, duplicate_of = "review", f"near duplicate of M-{mem.id} ({sim:.2f})", mem.id
                if sim >= close_sim:
                    related.append(int(mem.id))
                    if _has_conflict_cues(text, mem.content) and con.verdict == "pass":
                        con.verdict, con.reason = "warn", f"may contradict M-{mem.id}"
    stages += [dup, con, sc]

    # 7. evidence
    st = Stage("evidence")
    try:
        ev = validate_evidence(evidence) if evidence else []
        if not ev and source not in HUMAN_SOURCES:
            st.verdict, st.reason = "warn", "inferred claim without evidence"
    except ValidationError as exc:
        st.verdict, st.reason = "block", str(exc)[:200]
    stages.append(st)

    # 8. quality
    st = Stage("quality")
    q, notes = quality_score(text, category) if text else (0.0, ["empty"])
    floor = _env_float("CENTRALBRAIN_FIREWALL_MIN_QUALITY", 0.35)
    if q < floor:
        st.verdict, st.reason = "review", f"low quality {q:.2f}: " + "; ".join(notes[:3])
    elif notes:
        st.reason = "; ".join(notes[:2])
    st.data = {"score": round(q, 3)}
    stages.append(st)

    # 9. approval policy
    ap = Stage("approval")
    blocked = [s for s in stages if s.verdict == "block"]
    reviews = [s for s in stages if s.verdict == "review"]
    if blocked:
        outcome = "reject"
        ap.reason = "refused by " + ", ".join(s.name for s in blocked)
    elif user is not None and db.bot_must_draft(user, project):
        outcome, ap.verdict, ap.reason = "draft", "review", "bot policy for this space: a person confirms"
    elif reviews and source not in HUMAN_SOURCES:
        outcome, ap.verdict, ap.reason = "draft", "review", "needs a person: " + ", ".join(s.name for s in reviews)
    else:
        outcome = "admit"
        if reviews:
            ap.reason = "admitted (human source) despite: " + ", ".join(s.name for s in reviews)
    stages.append(ap)
    order = {n: i for i, n in enumerate(STAGES)}
    stages.sort(key=lambda s: order[s.name])
    return Admission(outcome=outcome, mode=m, stages=stages, content=text, quality=q, duplicate_of=duplicate_of,
                     related=related[:5])


def audit(db: Database, adm: Admission, *, user: User | None, project: str, surface: str) -> None:
    """Counts and stage names only - never the content."""
    if adm.outcome == "admit" and not adm.reasons:
        return
    try:
        db.write_audit(action=f"firewall.{adm.outcome}", user=user, project=project, target_type="memory_candidate",
                       detail={"surface": surface, "mode": adm.mode, "quality": round(adm.quality, 3),
                               "stages": {s.name: s.verdict for s in adm.stages if s.verdict != "pass"}})
    except Exception:  # noqa: BLE001
        pass


def gate(
    db: Database,
    *,
    project: str,
    category: str,
    content: str,
    importance: Any = 3,
    source: str = "ai_inferred",
    user: User | None = None,
    scope: str = "",
    evidence: list[dict[str, Any]] | None = None,
    surface: str = "mcp",
) -> dict[str, Any]:
    """Run the pipeline for a save request.

    Returns ``{"action": "proceed" | "reject" | "draft", "firewall": {...}, "message"?, "result"?}``. ``draft``
    already created the pending draft (``result`` is the proposal). ``report`` mode always proceeds.
    """
    adm = admit(db, project=project, category=category, content=content, source=source, user=user, scope=scope,
                evidence=evidence)
    audit(db, adm, user=user, project=project, surface=surface)
    fw = adm.to_dict()
    compact = {k: fw[k] for k in ("outcome", "mode", "quality", "duplicate_of", "related", "reasons")}
    if adm.mode != "enforce" or adm.outcome == "admit":
        return {"action": "proceed", "firewall": compact}
    if adm.outcome == "reject":
        scope = next((st for st in adm.stages if st.name == "scope"), None)
        if scope is not None and scope.data.get("forbidden"):
            raise ForbiddenError(scope.reason)  # permission problems keep their normal 403 / error path
        return {"action": "reject", "firewall": compact,
                "message": "Refused by the Memory Firewall: " + "; ".join(adm.reasons)}
    from central_brain.intelligence.memory import MemoryIntelligence

    decision = MemoryIntelligence(db).propose(project=project, category=category, content=content,
                                              importance=importance, source=source, user=user)
    out = decision.to_dict()
    out["review_required"] = True
    out["note"] = "Saved as a draft for a person to confirm (Memory Firewall: " + "; ".join(adm.reasons) + ")."
    out["firewall"] = compact
    return {"action": "draft", "firewall": compact, "result": out}
