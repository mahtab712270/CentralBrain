"""Grounded answers (Phase 13.2): Known / Evidence / Unknown, every claim cited.

``build()`` turns the sources an answer path already selected (memories, modules, code refs) into one structure:

- ``known``: claims, each with ``cites`` (``M-<id>``, ``MOD-<id>``, ``C-<id>``). A claim without a citation that
  resolves to an evidence item is never put here; it is reported in ``unsupported``.
- ``evidence``: the cited sources with space, excerpt, verification status, freshness and why it ranked.
- ``unknown``: what the sources do not establish - question terms no evidence mentions, terms no memory the
  caller can see mentions at all, and claims the answer path itself marked unsupported.
- ``contradictions``: open conflict links among the cited memories.
- ``confidence``: ``high`` / ``medium`` / ``low`` / ``none`` from the retrieval confidence.

Deterministic (no LLM). Works for the extractive Company Q&A, the LLM Search Engine and the reasoner. When the
caller abstained ("I don't know") ``known`` is empty and the weak leads appear only as evidence marked ``weak``.
"""

from __future__ import annotations

import os
import re
from typing import Any

FORMAT = "known-evidence-unknown/1"
_CITE = re.compile(r"\[(?:M|MOD|C)-\d+\]|\[\d+\]")
_SENT = re.compile(r"(?<=[.!?])\s+")
_OFF = {"0", "off", "false", "no"}


def enabled() -> bool:
    return (os.environ.get("CENTRALBRAIN_GROUNDED") or "on").strip().lower() not in _OFF


def _get(m: Any, key: str, default: Any = None) -> Any:
    return m.get(key, default) if isinstance(m, dict) else getattr(m, key, default)


def _excerpt(text: str, limit: int = 240) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def lead(text: str, limit: int = 280) -> str:
    text = " ".join((text or "").split())
    first = _SENT.split(text, maxsplit=1)[0]
    if len(first) < 60 and len(text) > len(first):
        first = " ".join(_SENT.split(text)[:2])
    return first if len(first) <= limit else first[: limit - 1].rstrip() + "…"


def memory_evidence(m: Any, *, weak: bool = False) -> dict[str, Any]:
    why = _get(m, "why") or {}
    item = {
        "id": f"M-{int(_get(m, 'id'))}",
        "kind": "memory",
        "space": _get(m, "project", ""),
        "category": _get(m, "category", ""),
        "excerpt": _excerpt(_get(m, "content", "")),
        "verification": _get(m, "verification_status", "") or "unverified",
        "updated_at": _get(m, "updated_at", ""),
        "source": _get(m, "source", ""),
    }
    if why.get("reasons"):
        item["why"] = list(why["reasons"])[:4]
    if why.get("code_refs"):
        item["code_refs"] = list(why["code_refs"])
    if weak:
        item["weak"] = True
    return item


def _covered_terms(db: Any, question: str, texts: list[str]) -> tuple[list[str], list[str]]:
    """(question words the evidence mentions, question words it does not), compared as stemmed lexemes."""
    try:
        pairs = db.query_lexeme_tokens(question)
    except Exception:  # noqa: BLE001
        return [], []
    if not pairs:
        return [], []
    blob = " ".join(texts)[:20000]
    try:
        with db.connect() as conn:
            row = conn.execute("SELECT tsvector_to_array(to_tsvector('english', %s)) AS lex", (blob,)).fetchone()
        have = set(row["lex"] or [])
    except Exception:  # noqa: BLE001
        return [], []
    seen: set[str] = set()
    hit, miss = [], []
    for token, lex in pairs:
        if lex in seen or len(lex) < 3:
            continue
        seen.add(lex)
        (hit if lex in have else miss).append(token)
    return hit, miss


_HEAD = re.compile(r"^\s*(?:\d\)\s*)?(Known|Summary|How it works[^—:\-]*|Incorporate[^—:\-]*|Unknown|Gaps)\b\s*[—:\-]?\s*",
                   re.I)


def _section(answer: str, name: str) -> str:
    out: list[str] = []
    inside = False
    for line in (answer or "").splitlines():
        m = _HEAD.match(line)
        if m:
            inside = m.group(1).strip().lower().startswith(name.lower())
            line = line[m.end():]
        if inside:
            out.append(line)
    return "\n".join(out)


def uncited_sentences(answer: str, *, section: str = "") -> list[str]:
    """Sentences of an LLM answer (optionally only one section) that carry no citation marker."""
    text = _section(answer, section) if section else (answer or "")
    out = []
    for s in _SENT.split(" ".join(text.split())):
        s = s.strip()
        if len(s) >= 25 and not _CITE.search(s) and not s.lower().startswith(("none", "no ", "n/a")):
            out.append(s)
    return out[:10]


def build(
    db: Any,
    question: str,
    *,
    answers: list[Any] | None = None,
    leads: list[Any] | None = None,
    claims: list[tuple[str, list[str]]] | None = None,
    modules: list[Any] | None = None,
    code: list[dict[str, Any]] | None = None,
    confidence: Any = None,
    unsupported: list[str] | None = None,
    abstained: bool = False,
) -> dict[str, Any]:
    answers = list(answers or [])
    evidence: list[dict[str, Any]] = [memory_evidence(m) for m in answers] if not abstained else []
    if abstained:
        evidence += [memory_evidence(m, weak=True) for m in (leads or [])[:3]]
    for mod in modules or []:
        evidence.append({"id": f"MOD-{int(_get(mod, 'id'))}", "kind": "module", "space": _get(mod, "project", ""),
                         "excerpt": _excerpt(_get(mod, "description", "") or _get(mod, "name", "")),
                         "name": _get(mod, "name", "")})
    for c in code or []:
        ref = c.get("ref") or (f"C-{c['id']}" if c.get("id") is not None else "")
        if ref:
            evidence.append({"id": ref, "kind": "code", "space": c.get("space", ""), "name": c.get("name", ""),
                             "entity_kind": c.get("kind", ""), "path": c.get("path", "")})
    ids = {e["id"] for e in evidence if not e.get("weak")}

    if claims is None:
        claims = [] if abstained else [(lead(_get(m, "content", "")), [f"M-{int(_get(m, 'id'))}"]) for m in answers[:3]]
    known, bad = [], list(unsupported or [])
    for text, cites in claims:
        ok = [c for c in cites if c in ids]
        if ok and not abstained:
            known.append({"claim": text, "cites": ok})
        elif text:
            bad.append(text)

    unknown: list[str] = []
    conf_d = confidence.to_dict() if hasattr(confidence, "to_dict") else (confidence or {})
    never = [t for t in (conf_d.get("unknown_terms") or [])]
    if never:
        unknown.append("No memory you can see mentions: " + ", ".join(sorted(set(never))[:8]))
    texts = [_get(m, "content", "") for m in answers] if not abstained else []
    _hit, miss = _covered_terms(db, question, texts) if texts else ([], [])
    miss = [t for t in miss if t.lower() not in {n.lower() for n in never}]
    if miss and known:
        unknown.append("The cited sources do not mention: " + ", ".join(miss[:8]))
    if abstained:
        unknown.insert(0, "Nothing you can see answers this with enough confidence.")
    for b in bad[:5]:
        unknown.append(f"Not established by the sources: {_excerpt(b, 160)}")

    contradictions: list[dict[str, Any]] = []
    mem_ids = [int(_get(m, "id")) for m in answers]
    if len(mem_ids) > 1 and not abstained:
        try:
            for link in db.open_conflict_links_among(mem_ids)[:5]:
                contradictions.append({"a": f"M-{link.from_memory_id}", "b": f"M-{link.to_memory_id}",
                                       "relationship": link.relationship})
        except Exception:  # noqa: BLE001
            pass

    if abstained or not known:
        level = "none"
    else:
        top = conf_d.get("top_similarity")
        kw = conf_d.get("keyword_hit") or conf_d.get("keyword_match")
        level = "high" if (kw or (top is not None and float(top) >= 0.72)) and not contradictions else "medium"
        if miss and len(miss) > len(_hit):
            level = "low" if level == "medium" else "medium"
    return {"format": FORMAT, "known": known, "evidence": evidence, "unknown": unknown,
            "contradictions": contradictions, "unsupported": bad, "confidence": level}


def claim_stats(g: dict[str, Any], expected_ids: list[int] | None = None) -> dict[str, float]:
    """Eval helpers: unsupported-claim rate and whether a known claim cites an expected memory."""
    known = g.get("known") or []
    total = len(known) + len(g.get("unsupported") or [])
    out = {"unsupported_rate": (len(g.get("unsupported") or []) / total) if total else 0.0}
    if expected_ids is not None:
        exp = {f"M-{i}" for i in expected_ids}
        out["claim_supported"] = 1.0 if any(exp & set(k["cites"]) for k in known) else 0.0
    return out
