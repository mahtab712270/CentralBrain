"""Phase 11.6: one question across every space the caller may read.

The answer is extractive and always cited: each sentence comes from a confirmed,
currently valid memory and carries ``[n]`` pointing at its source (space, memory id,
and the connector file when the memory came from one). When retrieval is not
confident the answer is exactly "I don't know" (plus, optionally, the weak leads,
clearly marked as not an answer). Drafts are never used. Permissions are the normal
search permissions, so a bot only ever sees its own spaces.
"""

from __future__ import annotations

import re
from typing import Any

from central_brain.intelligence import grounded
from central_brain.models import User, ValidationError

DONT_KNOW = "I don't know. Nothing you can see answers this with enough confidence."
MAX_Q = 500
_SENT = re.compile(r"(?<=[.!?])\s+")


def _lead(text: str, limit: int = 280) -> str:
    text = " ".join((text or "").split())
    first = _SENT.split(text, maxsplit=1)[0]
    if len(first) < 60 and len(text) > len(first):
        parts = _SENT.split(text)
        first = " ".join(parts[:2])
    return first if len(first) <= limit else first[: limit - 1].rstrip() + "…"


def company_ask(db: Any, question: str, *, user: User, limit: int = 8, source: str = "api",
                max_points: int = 3) -> dict[str, Any]:
    from central_brain.search_log import search_with_confidence

    q = " ".join((question or "").split())
    if not q:
        raise ValidationError("Ask a question")
    if len(q) > MAX_Q:
        raise ValidationError(f"Question too long (max {MAX_Q} characters)")
    spaces = None if user.is_super_admin else db.accessible_project_names(user)
    if spaces is not None and not spaces:
        return {"question": q, "status": "dont_know", "answer": DONT_KNOW, "sources": [], "leads": [],
                "spaces_searched": 0}
    answers, low, conf = search_with_confidence(db, query=q, project="", limit=max(1, min(limit, 20)), user=user,
                                                mode="hybrid", source=source)
    searched = len(spaces) if spaces is not None else len(db.list_projects(user=None))
    if not answers:
        code = _code_refs(db, q, user)
        decisions = _decision_refs(db, q, user, memory_ids=[m.id for m in low[:3]])
        playbooks = _playbook_refs(db, q, user)
        if playbooks:
            # Wave B 4.3.0: a published SOP in a space the caller can read answers "how do we..." questions.
            pts, srcs = [], []
            for n, pb in enumerate(playbooks[:max_points], start=1):
                lead = pb["summary"] or pb["lead"]
                pts.append(f"{pb['title']}: {lead} [{n}]")
                srcs.append({"n": n, "kind": "playbook", "playbook_id": pb["playbook_id"], "space": pb["space"],
                             "title": pb["title"], "citation": pb["citation"], "memory_id": None})
            return {"question": q, "status": "answered", "answer": "\n".join(pts), "sources": srcs,
                    "spaces": sorted({str(x["space"]) for x in srcs}), "confidence": conf.to_dict(),
                    "spaces_searched": searched, "code": code, "decisions": decisions,
                    "playbooks": playbooks}
        out = {"question": q, "status": "dont_know", "answer": DONT_KNOW, "sources": [],
               "leads": [{"space": m.project, "memory_id": m.id} for m in low[:3]],
               "confidence": conf.to_dict(), "spaces_searched": searched, "code": code,
               "decisions": decisions, "playbooks": []}
        if grounded.enabled():
            out["answer_structure"] = grounded.build(db, q, leads=low, confidence=conf, abstained=True)
        return out
    points, sources = [], []
    for n, m in enumerate(answers[:max_points], start=1):
        points.append(f"{_lead(m.content)} [{n}]")
        prov = db.memory_source_info(m.id) if m.source == "connector" else []
        sources.append({"n": n, "memory_id": m.id, "space": m.project, "category": m.category,
                        "updated_at": m.updated_at, "source": m.source,
                        "from": [{"connector": p["connector"], "kind": p["kind"], "title": p["title"]} for p in prov[:1]]})
    code = _code_refs(db, q, user)
    decisions = _decision_refs(db, q, user, memory_ids=[m.id for m in answers[:max_points]])
    n0 = len(sources)
    for i, d in enumerate(decisions, start=1):
        sources.append({"n": n0 + i, "kind": "decision", "decision_id": d["decision_id"],
                        "space": d["space"], "title": d["title"], "memory_id": None})
    playbooks = _playbook_refs(db, q, user)
    n1 = len(sources)
    for i, pb in enumerate(playbooks, start=1):
        sources.append({"n": n1 + i, "kind": "playbook", "playbook_id": pb["playbook_id"], "space": pb["space"],
                        "title": pb["title"], "citation": pb["citation"], "memory_id": None})
    out = {"question": q, "status": "answered", "answer": "\n".join(points), "sources": sources,
           "spaces": sorted({str(s["space"]) for s in sources}), "confidence": conf.to_dict(),
           "spaces_searched": searched, "code": code, "decisions": decisions,
           "playbooks": playbooks}
    if grounded.enabled():
        # Phase 13.2: Known (each answer point, cited M-<id>) / Evidence / Unknown.
        out["answer_structure"] = grounded.build(
            db, q, answers=answers[:max_points], confidence=conf, code=code,
            claims=[(_lead(m.content), [f"M-{m.id}"]) for m in answers[:max_points]])
    return out


def _code_refs(db: Any, question: str, user: User) -> list[dict[str, Any]]:
    """Phase 12.4: code entities the question names (C-<id>), from spaces the user may read. Never part of the
    memory answer itself, so "I don't know" stays "I don't know"."""
    fn = getattr(db, "code_refs_for_question", None)
    if fn is None:
        return []
    try:
        return list(fn(question, user=user))
    except Exception:  # noqa: BLE001 - code citations are best-effort and must never break Q&A
        return []


def _decision_refs(db: Any, question: str, user: User,
                  memory_ids: list[int] | None = None) -> list[dict[str, Any]]:
    """Wave B 4.1.0: accepted decisions related to the question or retrieved memories.

    Best-effort extra citations. Never changes the memory answer or "I don't know".
    """
    fn = getattr(db, "decisions_for_question", None)
    if fn is None:
        return []
    try:
        return list(fn(question, user=user, memory_ids=memory_ids or []))
    except Exception:  # noqa: BLE001 - decision citations must never break Q&A
        return []


def _playbook_refs(db: Any, question: str, user: User) -> list[dict[str, Any]]:
    """Wave B 4.3.0: published SOP playbooks (current version) that answer the question, cited as
    ``playbook:<slug>@vN``. Best-effort; never breaks Q&A."""
    fn = getattr(db, "playbooks_for_question", None)
    if fn is None:
        return []
    try:
        return list(fn(question, user=user))
    except Exception:  # noqa: BLE001
        return []
