"""Config files: keys only, never values (appsettings*.json, web/app.config, .env*)."""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from pathlib import Path
from typing import Any


def _json_keys(obj: Any, prefix: str = "") -> Iterator[str]:
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = f"{prefix}:{k}" if prefix else str(k)
            if isinstance(v, (dict, list)) and v:
                yield from _json_keys(v, key)
            else:
                yield key
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:50]):
            yield from _json_keys(v, f"{prefix}:{i}")


def keys_of(path: Path) -> list[str]:
    name = path.name.lower()
    if name.endswith(".json"):
        return list(_json_keys(json.loads(path.read_text("utf-8-sig", "replace"))))
    if name.endswith(".config"):
        keys = []
        for el in ET.parse(path).getroot().iter():
            if el.tag == "add" and el.get("key"):
                keys.append("appSettings:" + (el.get("key") or ""))
            elif el.tag == "add" and el.get("name") and el.get("connectionString") is not None:
                keys.append("connectionStrings:" + (el.get("name") or ""))
        return keys
    if name.startswith(".env"):
        return [ln.split("=", 1)[0].strip().removeprefix("export ").strip()
                for ln in path.read_text("utf-8", "replace").splitlines()
                if "=" in ln and not ln.lstrip().startswith("#")]
    return []


def run(path: Path, rel: str, out: dict[str, list[Any]]) -> None:
    try:
        keys = keys_of(path)
    except (ValueError, ET.ParseError, OSError):
        out["errors"].append(f"{rel}: config")
        return
    for k in dict.fromkeys(keys):
        if k:
            out["entities"].append({"kind": "config_key", "qn": k[:256], "path": rel})
