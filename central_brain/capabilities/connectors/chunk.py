"""Heading-aware chunks of at most 1,200 characters."""

from __future__ import annotations

import re

MAX_CHARS = 1200
MIN_CHARS = 20
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")


def _split_long(text: str, limit: int) -> list[str]:
    parts: list[str] = []
    buf = ""
    for para in re.split(r"\n\s*\n", text):
        para = para.strip()
        if not para:
            continue
        while len(para) > limit:
            cut = para.rfind(". ", 0, limit)
            cut = cut + 1 if cut > limit // 2 else limit
            piece, para = para[:cut].strip(), para[cut:].strip()
            if buf:
                parts.append(buf)
                buf = ""
            parts.append(piece)
        if len(buf) + len(para) + 2 <= limit:
            buf = f"{buf}\n\n{para}" if buf else para
        else:
            if buf:
                parts.append(buf)
            buf = para
    if buf:
        parts.append(buf)
    return parts


def chunk_text(text: str, title: str = "", limit: int = MAX_CHARS) -> list[str]:
    sections: list[tuple[str, list[str]]] = [("", [])]
    for line in text.split("\n"):
        m = _HEADING.match(line.strip())
        if m:
            sections.append((m.group(2).strip(), []))
        else:
            sections[-1][1].append(line)
    out: list[str] = []
    for heading, lines in sections:
        body = "\n".join(lines).strip()
        if not body:
            continue
        label = " — ".join(x for x in (title, heading) if x)
        prefix = f"From {label}:\n" if label else ""
        for piece in _split_long(body, max(200, limit - len(prefix))):
            if len(piece) >= MIN_CHARS:
                out.append(prefix + piece)
    return out
