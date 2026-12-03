"""Meeting ingest (Wave B 4.2.0): normalize notes/transcripts and extract candidates.

Pure functions, no database. Extraction is rule-based and deterministic: it only
proposes candidates; people confirm them as drafts later.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from central_brain.models import ValidationError

MEDIA_TYPES = ("txt", "md", "vtt", "docx", "paste")
MAX_BYTES = 2_000_000
MAX_TEXT = 400_000
MAX_ITEMS = 50

_VTT_TIMING = re.compile(
    r"^\s*(\d{1,2}:)?\d{1,2}:\d{2}[.,]\d{1,3}\s+-->\s+(\d{1,2}:)?\d{1,2}:\d{2}[.,]\d{1,3}.*$"
)
_VTT_VOICE = re.compile(r"<v(?:\.[^ >]+)?\s+([^>]+)>(.*?)(?:</v>|$)", re.IGNORECASE)
_TAG = re.compile(r"</?[a-zA-Z][^>]*>")

_DECISION = re.compile(
    r"^(?:decision|decided|agreed|resolution|final decision)\s*[:\-–]\s*(.+)$",
    re.IGNORECASE,
)
_DECISION_PHRASE = re.compile(
    r"^(?:we (?:have )?decided|we (?:have )?agreed|it was (?:decided|agreed)|"
    r"the decision is|we will go with|agreed to)\b.{6,}$",
    re.IGNORECASE,
)
_SELF = re.compile(r"^I(?:'ll| will| am going to)\s+(.{6,})$")
_ACTION = re.compile(
    r"^(?:action(?: item)?|ai|todo|to-do|follow[- ]up|next step)\s*[:\-–]\s*(.+)$",
    re.IGNORECASE,
)
_CHECKBOX = re.compile(r"^\[\s?\]\s+(.+)$")
_WILL = re.compile(
    r"^@?([A-Z][\w.'-]{1,30}(?:\s[A-Z][\w.'-]{1,30})?)\s+(?:will|to|is going to)\s+(.{6,})$"
)
_OWNER = re.compile(r"(?:\bowner\s*[:=]\s*|@)([A-Za-z][\w.'-]{1,30}(?:\s[A-Z][\w.'-]{1,30})?)")
_OWNER_PAREN = re.compile(r"\(([A-Z][\w.'-]{1,30}(?:\s[A-Z][\w.'-]{1,30})?)\)\s*$")
_DUE = re.compile(r"\b(?:by|due|due on|deadline)\s*[:]?\s*(\d{4}-\d{2}-\d{2})\b", re.IGNORECASE)
_BULLET = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+")
_SPEAKER = re.compile(r"^([A-Z][\w.'-]{1,30}(?:\s[A-Z][\w.'-]{1,30})?)\s*:\s+(.+)$")


@dataclass
class Candidate:
    kind: str  # "decision" | "action"
    text: str
    owner: str = ""
    due_on: date | None = None
    line: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "text": self.text,
            "owner": self.owner,
            "due_on": self.due_on.isoformat() if self.due_on else "",
            "line": self.line,
        }


def media_type_for(filename: str, declared: str = "") -> str:
    declared = (declared or "").strip().lower().lstrip(".")
    if declared:
        if declared == "markdown":
            declared = "md"
        if declared == "text":
            declared = "txt"
        if declared not in MEDIA_TYPES:
            raise ValidationError("media_type must be txt, md, vtt, docx, or paste")
        return declared
    name = (filename or "").lower()
    for ext in ("txt", "md", "vtt", "docx"):
        if name.endswith("." + ext):
            return ext
    if name.endswith(".markdown"):
        return "md"
    if name:
        raise ValidationError("unsupported file type: use .txt, .md, .vtt, or .docx")
    return "paste"


def vtt_to_text(raw: str) -> str:
    """WEBVTT → 'Speaker: line' text. Drops header, cue ids, timings, NOTE/STYLE blocks."""
    out: list[str] = []
    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    skip_block = False
    for i, line in enumerate(lines):
        s = line.strip()
        if i == 0 and s.upper().startswith("WEBVTT"):
            continue
        if not s:
            skip_block = False
            continue
        if skip_block:
            continue
        if s.startswith(("NOTE", "STYLE", "REGION")):
            skip_block = True
            continue
        if _VTT_TIMING.match(s):
            continue
        nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
        if (s.isdigit() or re.fullmatch(r"[\w-]{1,64}", s)) and _VTT_TIMING.match(nxt):
            continue  # cue identifier
        m = _VTT_VOICE.search(s)
        if m:
            text = _TAG.sub("", m.group(2)).strip()
            s = f"{m.group(1).strip()}: {text}" if text else ""
        else:
            s = _TAG.sub("", s).strip()
        if not s:
            continue
        if out and out[-1] == s:
            continue  # rolling captions repeat lines
        out.append(s)
    return "\n".join(out)


def decode_text(data: bytes) -> str:
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def normalize(data: bytes | str, media_type: str) -> str:
    """Return normalized plain text for a supported meeting source."""
    if isinstance(data, bytes):
        if len(data) > MAX_BYTES:
            raise ValidationError("file is too large (limit 2 MB)")
        if media_type == "docx":
            from central_brain.capabilities.connectors.normalize import (
                UnsupportedItem,
                docx_text,
            )

            try:
                text = docx_text(data)
            except UnsupportedItem as exc:
                raise ValidationError(str(exc)) from exc
            except Exception as exc:  # noqa: BLE001 - malformed XML etc.
                raise ValidationError("could not read the .docx file") from exc
        else:
            text = decode_text(data)
    else:
        if media_type == "docx":
            raise ValidationError("a .docx must be uploaded as a file")
        text = data
    if media_type == "vtt" or text.lstrip().upper().startswith("WEBVTT"):
        text = vtt_to_text(text)
    text = text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        raise ValidationError("the meeting text is empty")
    if len(text) > MAX_TEXT:
        raise ValidationError("the meeting text is too long (limit 400,000 characters)")
    return text


def _clean(s: str) -> str:
    s = _BULLET.sub("", s.strip())
    s = re.sub(r"^\*\*|\*\*$", "", s).strip()
    s = re.sub(r"^#+\s*", "", s)
    return s.strip()


def _due(text: str) -> date | None:
    m = _DUE.search(text)
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


def _owner(text: str) -> str:
    m = _OWNER.search(text) or _OWNER_PAREN.search(text)
    if m:
        return m.group(1).strip()
    w = _WILL.match(text)
    return w.group(1).strip() if w else ""


def extract(text: str) -> list[Candidate]:
    """Find decision and action-item lines. Capped at MAX_ITEMS; de-duplicated."""
    found: list[Candidate] = []
    seen: set[tuple[str, str]] = set()
    section = ""
    for n, raw in enumerate(text.split("\n"), start=1):
        line = _clean(raw)
        if not line:
            continue
        low = line.lower().rstrip(":")
        if low in {"decisions", "decisions made", "key decisions", "agreed"}:
            section = "decision"
            continue
        if low in {"action items", "actions", "next steps", "todo", "to do", "follow-ups", "follow ups"}:
            section = "action"
            continue
        if raw.lstrip().startswith("#"):
            section = ""
            continue
        speaker = ""
        sm = _SPEAKER.match(line)
        body = line
        if sm and not _DECISION.match(line) and not _ACTION.match(line):
            speaker, body = sm.group(1), sm.group(2).strip()
        cand: Candidate | None = None
        m = _DECISION.match(body)
        if m and len(m.group(1).strip()) >= 6:
            cand = Candidate("decision", m.group(1).strip(), line=n)
        elif _DECISION_PHRASE.match(body):
            cand = Candidate("decision", body, line=n)
        else:
            m = _ACTION.match(body) or _CHECKBOX.match(body)
            selfm = _SELF.match(body)
            w = _WILL.match(body)
            if m and len(m.group(1).strip()) >= 4:
                t = m.group(1).strip()
                cand = Candidate("action", t, owner=_owner(t), due_on=_due(t), line=n)
            elif selfm and speaker and (section == "action" or _due(body)):
                cand = Candidate("action", body, owner=speaker, due_on=_due(body), line=n)
            elif w and (section == "action" or _due(body)):
                cand = Candidate("action", body, owner=w.group(1), due_on=_due(body), line=n)
            elif section == "decision" and _BULLET.match(raw) and len(body) >= 6:
                cand = Candidate("decision", body, line=n)
            elif section == "action" and _BULLET.match(raw) and len(body) >= 4:
                cand = Candidate("action", body, owner=_owner(body), due_on=_due(body), line=n)
        if cand is None:
            continue
        cand.text = cand.text[:1000]
        key = (cand.kind, cand.text.lower())
        if key in seen:
            continue
        seen.add(key)
        found.append(cand)
        if len(found) >= MAX_ITEMS:
            break
    return found
