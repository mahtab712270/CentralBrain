"""Budgeted context packing for Search Engine RAG."""

from __future__ import annotations

import re
from typing import Any

MAX_MODULES = 5
MAX_FILES_PER_MODULE = 12
FILE_PREVIEW_CHARS = 2500
MODULE_CONTEXT_CHAR_BUDGET = 24_000
UI_FILE_PREVIEW_CHARS = 800

_TOKEN_RE = re.compile(r"[a-z0-9_]+", re.IGNORECASE)


def query_tokens(query: str) -> set[str]:
    return {t.lower() for t in _TOKEN_RE.findall(query or "") if len(t) > 1}


def rank_module_files(query: str, files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rank files by path/content token overlap with the query (path weighted higher)."""
    tokens = query_tokens(query)
    if not files:
        return []

    def score(f: dict[str, Any]) -> tuple[float, str]:
        path = str(f.get("path") or "").lower()
        content = str(f.get("content") or "").lower()[:2000]
        s = 0.0
        for t in tokens:
            if t in path:
                s += 3.0
            if t in content:
                s += 1.0
        if str(f.get("kind") or "") == "code":
            s += 0.1
        return (-s, path)

    return sorted(files, key=score)


def pack_memory_lines(memories: list[dict[str, Any]]) -> list[str]:
    from central_brain.intelligence.untrusted import memory_block

    lines: list[str] = []
    for m in memories:
        if m.get("status") == "archived":
            continue
        lines.append(
            "- "
            + memory_block(
                m["id"],
                m.get("content"),
                source=m.get("source"),
                importance=m.get("importance"),
                status=m.get("status"),
                verification=m.get("verification_status"),
                scope=m.get("scope"),
                note=m.get("conflict_note"),
            )
        )
    return lines


def pack_memory_section(memories: list[dict[str, Any]]) -> str:
    from central_brain.intelligence.untrusted import UNTRUSTED_NOTICE

    lines = [UNTRUSTED_NOTICE, "Memories:"]
    mem_lines = pack_memory_lines(memories)
    if mem_lines:
        lines.extend(mem_lines)
    else:
        lines.append("(none)")
    return "\n".join(lines)


def pack_module_section(
    modules: list[dict[str, Any]],
    *,
    query: str = "",
    char_budget: int = MODULE_CONTEXT_CHAR_BUDGET,
) -> str:
    """Build Modules: section with ranked, truncated file previews."""
    parts: list[str] = ["Modules:"]
    used = len(parts[0]) + 1
    for mod in modules[:MAX_MODULES]:
        mid = mod.get("id")
        header = (
            f"- id={mid} slug={mod.get('slug')} title={mod.get('title')} "
            f"category={mod.get('category')} stack={mod.get('stack')}\n"
            f"  description: {mod.get('description') or ''}\n"
            f"  incorporate_notes: {mod.get('incorporate_notes') or ''}"
        )
        if used + len(header) + 1 > char_budget:
            break
        parts.append(header)
        used += len(header) + 1

        all_files = list(mod.get("files") or [])
        ranked = rank_module_files(query, all_files)
        selected = ranked[:MAX_FILES_PER_MODULE]
        selected_ids = {f.get("id") for f in selected if f.get("id") is not None}
        omitted = [
            str(f.get("path") or "")
            for f in all_files
            if f.get("id") not in selected_ids and f.get("path")
        ]
        # Also omit ranked files that did not fit budget
        budget_skipped: list[str] = []

        for f in selected:
            preview = str(f.get("content") or "")[:FILE_PREVIEW_CHARS]
            line = f"  file path={f.get('path')} kind={f.get('kind')}:\n    {preview}"
            if used + len(line) + 1 > char_budget:
                budget_skipped.append(str(f.get("path") or ""))
                continue
            parts.append(line)
            used += len(line) + 1

        rest = [p for p in (budget_skipped + omitted) if p]
        if rest:
            shown = ", ".join(rest[:20])
            more = f" (+{len(rest) - 20} more)" if len(rest) > 20 else ""
            inv = f"  … and {len(rest)} more: {shown}{more}"
            if used + len(inv) + 1 <= char_budget:
                parts.append(inv)
                used += len(inv) + 1

    if len(parts) == 1:
        parts.append("(none)")
    return "\n".join(parts)


def build_search_engine_context(
    *,
    project: str,
    intent: str,
    memories: list[dict[str, Any]],
    modules: list[dict[str, Any]],
    query: str = "",
) -> str:
    lines: list[str] = [
        f"Project: {project}",
        f"Intent: {intent}",
        pack_memory_section(memories),
        pack_module_section(modules, query=query),
    ]
    return "\n".join(lines)


def build_memories_only_context(
    *,
    project: str,
    intent: str,
    memories: list[dict[str, Any]],
) -> str:
    return "\n".join(
        [
            f"Project: {project}",
            f"Intent: {intent}",
            pack_memory_section(memories),
        ]
    )


def build_modules_only_context(
    *,
    project: str,
    intent: str,
    modules: list[dict[str, Any]],
    query: str = "",
) -> str:
    return "\n".join(
        [
            f"Project: {project}",
            f"Intent: {intent}",
            pack_module_section(modules, query=query),
        ]
    )


def module_to_context_dict(
    module: Any,
    files: list[Any] | None = None,
    *,
    query: str = "",
    preview_chars: int = FILE_PREVIEW_CHARS,
) -> dict[str, Any]:
    """Compact module dict for LLM context and related/supporting payloads."""
    data = module.to_dict() if hasattr(module, "to_dict") else dict(module)
    file_dicts: list[dict[str, Any]] = []
    for f in files or []:
        if hasattr(f, "to_dict"):
            fd = f.to_dict()
        else:
            fd = dict(f)
        content = fd.get("content")
        file_dicts.append(
            {
                "id": fd.get("id"),
                "path": fd.get("path"),
                "kind": fd.get("kind"),
                "content": (
                    str(content)[:preview_chars] if content is not None else ""
                ),
            }
        )
    if query and file_dicts:
        file_dicts = rank_module_files(query, file_dicts)[:MAX_FILES_PER_MODULE]
    data["files"] = file_dicts
    return data


def module_summary_dict(mod: dict[str, Any]) -> dict[str, Any]:
    """Public response shape without full file bodies."""
    return {
        "id": mod.get("id"),
        "project": mod.get("project"),
        "slug": mod.get("slug"),
        "title": mod.get("title"),
        "description": mod.get("description"),
        "category": mod.get("category"),
        "stack": mod.get("stack"),
        "version": mod.get("version"),
        "incorporate_notes": mod.get("incorporate_notes"),
        "status": mod.get("status"),
        "file_count": mod.get("file_count"),
        "created_at": mod.get("created_at"),
        "updated_at": mod.get("updated_at"),
    }


def module_detail_dict(
    mod: dict[str, Any],
    *,
    preview_chars: int = UI_FILE_PREVIEW_CHARS,
) -> dict[str, Any]:
    """Supporting-module payload with short file previews for the UI."""
    base = module_summary_dict(mod)
    files_out: list[dict[str, Any]] = []
    for f in list(mod.get("files") or [])[:MAX_FILES_PER_MODULE]:
        files_out.append(
            {
                "id": f.get("id"),
                "path": f.get("path"),
                "kind": f.get("kind"),
                "content_preview": str(f.get("content") or "")[:preview_chars],
            }
        )
    base["files"] = files_out
    if base.get("file_count") is None:
        base["file_count"] = len(files_out)
    return base
