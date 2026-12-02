"""NuGet dependencies from .csproj PackageReference / packages.config (package id and version only)."""
from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


def run(path: Path, rel: str, out: dict[str, list[Any]]) -> None:
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        out["errors"].append(f"{rel}: project")
        return
    out["entities"].append({"kind": "project_file", "qn": rel, "path": rel})
    for el in root.iter():
        tag = el.tag.rsplit("}", 1)[-1]
        pkg = ver = None
        if tag == "PackageReference":
            pkg = el.get("Include") or el.get("Update")
            ver = el.get("Version") or next((c.text for c in el if c.tag.rsplit("}", 1)[-1] == "Version"), None)
        elif tag == "package":
            pkg, ver = el.get("id"), el.get("version")
        elif tag == "ProjectReference":
            inc = (el.get("Include") or "").replace("\\", "/")
            if inc:
                out["edges"].append({"kind": "project_ref", "src": rel, "dst": inc.rsplit("/", 1)[-1], "path": rel})
            continue
        if pkg:
            out["edges"].append({"kind": "dependency", "src": rel, "dst": pkg[:200], "version": (ver or "")[:40],
                                 "path": rel})
