"""EF6 database-first: entity type -> store table and function import -> procedure (names only)."""
from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


def run(path: Path, rel: str, out: dict[str, list[Any]]) -> None:
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        out["errors"].append(f"{rel}: edmx")
        return
    container = ""
    for el in root.iter():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "EntityContainerMapping":
            container = el.get("CdmEntityContainer") or container
        elif tag == "EntityTypeMapping":
            tn = (el.get("TypeName") or "").replace("IsTypeOf(", "").rstrip(")").split(".")[-1]
            for frag in el:
                if frag.tag.endswith("MappingFragment") and frag.get("StoreEntitySet") and tn:
                    out["edges"].append({"kind": "maps_to", "src": tn, "dst": "table:" + frag.get("StoreEntitySet", ""),
                                         "via": "edmx", "path": rel, "context": container})
        elif tag == "FunctionImportMapping" and el.get("FunctionName"):
            out["edges"].append({"kind": "maps_to", "src": el.get("FunctionImportName") or "",
                                 "dst": "proc:" + (el.get("FunctionName") or "").split(".")[-1], "via": "edmx",
                                 "path": rel, "context": container})
