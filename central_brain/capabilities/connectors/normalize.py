"""Turn a fetched file into plain text (md/txt as is, docx, pdf, html)."""

from __future__ import annotations

import io
import re
import zipfile
from html.parser import HTMLParser
from xml.etree import ElementTree as ET

MAX_BYTES = 5 * 1024 * 1024
TEXT_EXTS = {".md", ".markdown", ".txt"}
SUPPORTED_EXTS = TEXT_EXTS | {".docx", ".pdf", ".html", ".htm"}
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class UnsupportedItem(Exception):
    """The item is skipped (binary, too large, unsupported or empty)."""


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", errors="replace")


def docx_text(data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            xml = zf.read("word/document.xml")
    except (zipfile.BadZipFile, KeyError) as exc:
        raise UnsupportedItem("not a valid .docx") from exc
    root = ET.fromstring(xml)
    lines: list[str] = []
    for p in root.iter(f"{_W}p"):
        style = p.find(f"{_W}pPr/{_W}pStyle")
        text = "".join(t.text or "" for t in p.iter(f"{_W}t")).strip()
        if not text:
            continue
        val = (style.get(f"{_W}val") if style is not None else "") or ""
        m = re.match(r"(?i)heading\s*([1-6])", val)
        level = int(m.group(1)) if m else (1 if val.lower() == "title" else 0)
        if level:
            lines.append("#" * level + " " + text)
        else:
            lines.append(text)
    return "\n\n".join(lines)


def pdf_text(data: bytes) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - dependency present in the image
        raise UnsupportedItem("pdf support not installed") from exc
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise UnsupportedItem("encrypted pdf")
        return "\n\n".join((page.extract_text() or "").strip() for page in reader.pages)
    except UnsupportedItem:
        raise
    except Exception as exc:  # noqa: BLE001 - malformed pdf
        raise UnsupportedItem("unreadable pdf") from exc


class _Strip(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs) -> None:  # type: ignore[no-untyped-def]
        if tag in ("script", "style"):
            self._skip += 1
        elif tag in ("p", "br", "div", "li", "tr") or re.match(r"h[1-6]$", tag):
            self.parts.append("\n\n" + ("#" * int(tag[1]) + " " if re.match(r"h[1-6]$", tag) else ""))

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_text(data: bytes) -> str:
    p = _Strip()
    p.feed(_decode(data))
    return "".join(p.parts)


def to_text(data: bytes, ext: str) -> str:
    ext = (ext or "").lower()
    if len(data) > MAX_BYTES:
        raise UnsupportedItem("file larger than 5 MB")
    if ext not in SUPPORTED_EXTS:
        raise UnsupportedItem(f"unsupported type {ext or '(none)'}")
    if ext in TEXT_EXTS:
        if b"\x00" in data[:4096] and not data.startswith((b"\xff\xfe", b"\xfe\xff")):
            raise UnsupportedItem("binary content")
        text = _decode(data)
    elif ext == ".docx":
        text = docx_text(data)
    elif ext == ".pdf":
        text = pdf_text(data)
    else:
        text = html_text(data)
    text = text.replace("\x00", "")  # PDFs/docx can carry NUL bytes; Postgres text cannot store them
    text = re.sub(r"\r\n?", "\n", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        raise UnsupportedItem("no text")
    return text
