"""Our own enrichers (tree-sitter C# + XML/JSON): ASP.NET routes and filters, DI, EF, config keys, dependencies.

Every enricher returns structure only. String literals are read solely to learn route templates, table names and
config *keys*; no value is ever emitted.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from code_indexer.enrichers import config_keys, dependencies, edmx


def empty() -> dict[str, list[Any]]:
    return {"entities": [], "edges": [], "endpoints": [], "uses": [], "errors": []}


def run_all(root: Path, code_files: list[str], meta_files: list[str]) -> dict[str, list[Any]]:
    out = empty()
    cs = [r for r in code_files if r.lower().endswith(".cs")]
    if cs:
        from code_indexer.enrichers import aspnet  # needs tree-sitter-c-sharp

        aspnet.run(root, cs, out)
    for rel in meta_files:
        low = rel.lower()
        p = root / rel
        if low.endswith(".edmx"):
            edmx.run(p, rel, out)
        elif low.endswith((".csproj", ".vbproj")) or low.rsplit("/", 1)[-1] == "packages.config":
            dependencies.run(p, rel, out)
        else:
            config_keys.run(p, rel, out)
    return out
