"""Phase 13.5: module intelligence - manifest, compatibility check against the code graph.

The manifest lives with the module as the file ``module.manifest.json`` (kind ``config``), so no migration is needed.
Nothing here installs or activates anything: the compat check only reads the target space's code graph.
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any

from central_brain.models import ValidationError

if TYPE_CHECKING:
    from central_brain.db.database import Database
    from central_brain.models import User

MANIFEST_PATH = "module.manifest.json"
FORMAT = "cb-module-manifest/1"
LIST_FIELDS = ("stacks", "project_types", "dependencies", "required_config", "db_changes", "api_changes", "provides",
               "known_conflicts", "install_steps", "remove_steps", "tests", "changelog")
DB_ACTIONS = ("create_table", "alter_table", "drop_table", "create_procedure", "alter_procedure")
PROVIDE_KINDS = ("class", "interface", "controller", "service", "db_table", "db_procedure", "api_endpoint", "file")
SECRET_HINT = ("password", "secret", "token", "apikey", "api_key", "connectionstring")


def _strs(v: Any, field: str, limit: int = 100) -> list[str]:
    if v is None:
        return []
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise ValidationError(f"manifest.{field} must be a list of strings")
    return [x.strip()[:300] for x in v if x.strip()][:limit]


def validate_manifest(raw: Any) -> dict[str, Any]:
    """Normalise a manifest; reject anything that looks like a config *value* (keys only)."""
    if not isinstance(raw, dict):
        raise ValidationError("manifest must be an object")
    m: dict[str, Any] = {"format": FORMAT, "version": str(raw.get("version") or "1.0.0")[:40]}
    for f in ("stacks", "project_types", "install_steps", "remove_steps", "tests", "known_conflicts"):
        m[f] = _strs(raw.get(f), f)
    m["stacks"] = [s.lower() for s in m["stacks"]]
    cfg = raw.get("required_config") or []
    if not isinstance(cfg, list):
        raise ValidationError("manifest.required_config must be a list of config keys")
    keys = []
    for c in cfg:
        if isinstance(c, dict):
            if "value" in c:
                raise ValidationError("manifest.required_config holds keys only, never values")
            c = c.get("key", "")
        if not isinstance(c, str) or "=" in c:
            raise ValidationError("manifest.required_config holds keys only, never values")
        if c.strip():
            keys.append(c.strip()[:200])
    m["required_config"] = keys
    deps = []
    for d in raw.get("dependencies") or []:
        if isinstance(d, str):
            kind, _, name = d.partition(":") if ":" in d else ("any", "", d)
            d = {"kind": kind, "name": name}
        if not isinstance(d, dict) or not str(d.get("name", "")).strip():
            raise ValidationError("manifest.dependencies items need a name")
        deps.append({"kind": str(d.get("kind") or "any").strip().lower(), "name": str(d["name"]).strip()[:200]})
    m["dependencies"] = deps
    dbc = []
    for d in raw.get("db_changes") or []:
        if not isinstance(d, dict) or d.get("action") not in DB_ACTIONS or not str(d.get("name", "")).strip():
            raise ValidationError(f"manifest.db_changes items need action ({', '.join(DB_ACTIONS)}) and name")
        dbc.append({"action": d["action"], "name": str(d["name"]).strip()[:200]})
    m["db_changes"] = dbc
    api = []
    for a in raw.get("api_changes") or []:
        if isinstance(a, str):
            verb, _, route = a.strip().partition(" ")
            a = {"method": verb, "route": route}
        if not isinstance(a, dict) or not str(a.get("route", "")).strip():
            raise ValidationError("manifest.api_changes items need method and route")
        api.append({"method": str(a.get("method") or "GET").upper()[:10], "route": str(a["route"]).strip().strip("/")})
    m["api_changes"] = api
    prov = []
    for p in raw.get("provides") or []:
        if isinstance(p, str):
            kind, _, name = p.partition(":")
            p = {"kind": kind, "name": name}
        if not isinstance(p, dict) or p.get("kind") not in PROVIDE_KINDS or not str(p.get("name", "")).strip():
            raise ValidationError(f"manifest.provides items need kind ({', '.join(PROVIDE_KINDS)}) and name")
        prov.append({"kind": p["kind"], "name": str(p["name"]).strip()[:200]})
    m["provides"] = prov
    m["changelog"] = _strs(raw.get("changelog"), "changelog")
    return m


def checksums(files: list[Any]) -> dict[str, str]:
    out = {}
    for f in files:
        if f.path == MANIFEST_PATH:
            continue
        out[f.path] = "sha256:" + hashlib.sha256((f.content or "").encode("utf-8")).hexdigest()
    return dict(sorted(out.items()))


def _stored(files: list[Any]) -> dict[str, Any] | None:
    for f in files:
        if f.path == MANIFEST_PATH:
            try:
                return json.loads(f.content)
            except (TypeError, ValueError):
                return None
    return None


def get_manifest(db: Database, module_id: int, *, user: User) -> dict[str, Any]:
    """Stored manifest (validated) plus fresh checksums and a drift flag; a derived draft if none is stored."""
    mod = db.require_module_access(user, int(module_id), "read")
    files = db.list_module_files(mod.id)
    raw = _stored(files)
    sums = checksums(files)
    if raw is None:
        stacks = [] if mod.stack in ("mixed", "other") else [mod.stack]
        m = validate_manifest({"version": mod.version, "stacks": stacks})
        m.update(module_id=mod.id, stored=False, checksums=sums, checksum_drift=[])
        return m
    m = validate_manifest(raw)
    saved = raw.get("checksums") if isinstance(raw.get("checksums"), dict) else {}
    drift = sorted(p for p in set(saved) | set(sums) if saved.get(p) != sums.get(p))
    m.update(module_id=mod.id, stored=True, checksums=sums, checksum_drift=drift)
    return m


def save_manifest(db: Database, module_id: int, raw: Any, *, user: User) -> dict[str, Any]:
    mod = db.require_module_access(user, int(module_id), "write")
    m = validate_manifest(raw)
    m["checksums"] = checksums(db.list_module_files(mod.id))
    db.save_module_file(mod.id, path=MANIFEST_PATH, kind="config", content=json.dumps(m, indent=2), user=user)
    return get_manifest(db, mod.id, user=user)


# ---- compatibility check ---------------------------------------------------------------------------------------

def _norm(s: str) -> str:
    return "".join(ch for ch in (s or "").lower() if ch.isalnum())


def detect_stacks(rows: list[dict[str, Any]]) -> list[str]:
    st: set[str] = set()
    for r in rows:
        p = (r.get("path") or "").lower()
        k = r.get("kind")
        if p.endswith(".cs"):
            st.update(("dotnet", "csharp"))
        if p.endswith("web.config"):
            st.update(("aspnet", "aspnet-classic"))
        if p.endswith("appsettings.json"):
            st.update(("aspnet", "aspnet-core"))
        if k == "controller":
            st.update(("aspnet", "mvc"))
        if k == "db_context":
            st.add("ef")
        if k in ("db_table", "db_procedure"):
            st.add("sqlserver")
        if p.endswith((".kt", ".java")):
            st.add("android")
    return sorted(st)


def compat_check(db: Database, module_id: int, project: str, *, user: User) -> dict[str, Any]:
    """Can this module go into ``project``? Read-only; uses the space's active code graph."""
    manifest = get_manifest(db, module_id, user=user)
    db.require_project_access(user, project, "read")
    with db.connect() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT id, kind, name, qualified_name, path, attrs FROM code_entities "
            "WHERE project = %s AND removed_at IS NULL", (project,)).fetchall()]
    if not rows:
        return {"module_id": int(module_id), "project": project, "compatible": None, "has_code_map": False,
                "reason": "the space has no code map yet (index it first)", "manifest_stored": manifest["stored"]}
    by_name: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        for key in {_norm(r["name"]), _norm((r["qualified_name"] or "").rsplit(".", 1)[-1])}:
            by_name.setdefault(key, []).append(r)

    def find(name: str, kinds: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        return [r for r in by_name.get(_norm(name), []) if kinds is None or r["kind"] in kinds]

    def ref(r: dict[str, Any]) -> dict[str, Any]:
        return {"id": f"C-{r['id']}", "kind": r["kind"], "name": r["name"], "path": r["path"] or ""}

    conflicts: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    warnings: list[str] = []
    touched: set[str] = set()

    stacks = detect_stacks(rows)
    if manifest["stacks"] and not set(manifest["stacks"]) & set(stacks):
        conflicts.append({"type": "stack", "detail": f"module stacks {manifest['stacks']} not found in the space "
                          f"(detected {stacks})"})

    code_kinds = ("class", "interface", "controller", "db_context")
    for p in manifest["provides"]:
        kinds = {"db_table": ("db_table",), "db_procedure": ("db_procedure",), "api_endpoint": ("api_endpoint",),
                 "file": ("file",)}.get(p["kind"], code_kinds)
        for r in find(p["name"], kinds)[:5]:
            conflicts.append({"type": "name_clash", "provides": p, "existing": ref(r)})
            if r["path"]:
                touched.add(r["path"])

    for d in manifest["db_changes"]:
        kind = "db_procedure" if "procedure" in d["action"] else "db_table"
        hits = find(d["name"], (kind,))
        if d["action"].startswith("create") and hits:
            conflicts.append({"type": "db_exists", "change": d, "existing": ref(hits[0])})
        elif not d["action"].startswith("create") and not hits:
            missing.append({"type": "db_missing", "change": d})

    endpoints = [r for r in rows if r["kind"] == "api_endpoint"]
    for a in manifest["api_changes"]:
        want = _norm(a["route"])
        for r in endpoints:
            attrs = r.get("attrs") or {}
            verbs = [v.upper() for v in (attrs.get("verbs") or [])] or [r["name"].split(" ", 1)[0].upper()]
            if _norm(attrs.get("route") or r["name"].split(" ", 1)[-1]) == want and a["method"] in verbs:
                conflicts.append({"type": "route_clash", "change": a, "existing": ref(r)})
                if r["path"]:
                    touched.add(r["path"])

    for d in manifest["dependencies"]:
        kinds = None if d["kind"] in ("any", "") else ((d["kind"],) if d["kind"] != "class" else code_kinds + ("external",))
        if not find(d["name"], kinds):
            missing.append({"type": "dependency", "dependency": d})

    cfg_keys = {_norm(r["name"]) for r in rows if r["kind"] == "config_key"}
    for k in manifest["required_config"]:
        if _norm(k) not in cfg_keys:
            missing.append({"type": "config_key", "key": k})
    for k in manifest["known_conflicts"]:
        for r in find(k)[:3]:
            conflicts.append({"type": "known_conflict", "name": k, "existing": ref(r)})

    files = [f for f in db.list_module_files(int(module_id)) if f.path != MANIFEST_PATH and f.kind != "docs"]
    existing_paths = {(r["path"] or "").lower().rsplit("/", 1)[-1]: r for r in rows if r["kind"] == "file"}
    new_files = []
    for f in files:
        base = f.path.lower().rsplit("/", 1)[-1]
        if base in existing_paths:
            touched.add(existing_paths[base]["path"])
            warnings.append(f"{f.path} has the same file name as {existing_paths[base]['path']}")
        else:
            new_files.append(f.path)
    if not manifest["stored"]:
        warnings.append("no manifest stored: only the stack was checked")
    hard_missing = [m for m in missing if m["type"] in ("dependency", "db_missing")]
    return {
        "module_id": int(module_id), "project": project, "has_code_map": True,
        "compatible": not conflicts and not hard_missing,
        "conflicts": conflicts, "missing": missing, "warnings": warnings,
        "files_touched": sorted(touched), "new_files": sorted(new_files),
        "migration_required": bool(manifest["db_changes"]),
        "detected_stacks": stacks, "manifest_stored": manifest["stored"],
        "checksum_drift": manifest.get("checksum_drift", []),
    }
