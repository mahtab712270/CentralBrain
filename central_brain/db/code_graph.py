"""Phase 12.1: code graph storage and ingest (structure only), scoped by space.

The client indexer (``code_indexer``: Graphify + our enrichers) sends a payload of
names, kinds, paths, line numbers and edges. This module validates it and upserts
it. It never stores code bodies or config values: any value-like attribute rejects
the whole payload, labels are secret-scanned (entity dropped) and PII-redacted.
"""

from __future__ import annotations

import json
import re
from typing import Any

from central_brain.models import User, ValidationError

PAYLOAD_FORMAT = "centralbrain.code-graph/1"
ENTITY_KINDS = frozenset({
    "file", "namespace", "class", "interface", "struct", "enum", "record", "method", "function", "property",
    "field", "controller", "api_endpoint", "db_context", "db_table", "db_view", "db_procedure", "config_key",
    "dependency", "view", "external", "document", "concept", "image", "media", "rationale", "group",
})
EDGE_KINDS = frozenset({
    "contains", "defines", "inherits", "implements", "injects", "binds", "calls", "exposes", "reads", "writes",
    "uses", "maps_to", "fk", "references", "references_config", "depends_on", "renders", "relates_to",
})
CONFIDENCE = {"EXTRACTED": 1.0, "INFERRED": 0.5, "AMBIGUOUS": 0.3}
FORBIDDEN_ATTR_KEYS = frozenset({
    "value", "values", "default_value", "body", "text", "content", "source_code", "code", "literal",
    "password", "secret", "token", "connection_string", "connectionstring",
})
LIMITS = {"entities": 250_000, "edges": 500_000, "communities": 20_000, "file_changes": 100_000,
          "name": 256, "qualified_name": 512, "path": 512, "signature": 300, "attr_keys": 24, "attr_value": 300,
          "attr_list": 32}
_KEY = re.compile(r"^[\w.:/\\<>,`~#@$\-\[\] ()=+*&|!?{}']{1,512}$")


def _clean_attrs(attrs: Any, where: str) -> dict[str, Any]:
    if attrs in (None, ""):
        return {}
    if not isinstance(attrs, dict):
        raise ValidationError(f"{where}: attrs must be an object")
    if len(attrs) > LIMITS["attr_keys"]:
        raise ValidationError(f"{where}: too many attrs")
    out: dict[str, Any] = {}
    for k, v in attrs.items():
        key = str(k)
        if key.lower() in FORBIDDEN_ATTR_KEYS:
            raise ValidationError(f"{where}: attribute '{key}' is not allowed (structure only; never values or bodies)")
        if isinstance(v, bool) or isinstance(v, (int, float)) or v is None:
            out[key] = v
        elif isinstance(v, str):
            out[key] = v[: LIMITS["attr_value"]]
        elif isinstance(v, list) and all(isinstance(x, (str, int, float, bool)) for x in v):
            out[key] = [x[: LIMITS["attr_value"]] if isinstance(x, str) else x for x in v[: LIMITS["attr_list"]]]
        else:
            raise ValidationError(f"{where}: attribute '{key}' must be a scalar or a list of scalars")
    return out


def _strings_of(e: dict[str, Any]) -> list[str]:
    vals = [e["name"], e["qualified_name"], e["signature"], e["path"]]
    for v in e["attrs"].values():
        if isinstance(v, str):
            vals.append(v)
        elif isinstance(v, list):
            vals.extend(x for x in v if isinstance(x, str))
    return vals


def validate_payload(payload: Any) -> dict[str, Any]:
    """Normalise and validate a client payload. Raises ValidationError; returns clean lists + rejections."""
    from central_brain.capabilities.connectors.scrub import looks_secret, redact_pii

    if not isinstance(payload, dict):
        raise ValidationError("Payload must be a JSON object")
    if payload.get("format") != PAYLOAD_FORMAT:
        raise ValidationError(f"Unsupported payload format (expected {PAYLOAD_FORMAT})")
    mode = payload.get("mode", "full")
    if mode not in ("full", "incremental"):
        raise ValidationError("mode must be 'full' or 'incremental'")
    ents_in = payload.get("entities") or []
    edges_in = payload.get("edges") or []
    comms_in = payload.get("communities") or []
    changes_in = payload.get("file_changes") or []
    for name, lst in (("entities", ents_in), ("edges", edges_in), ("communities", comms_in),
                      ("file_changes", changes_in)):
        if not isinstance(lst, list):
            raise ValidationError(f"{name} must be a list")
        if len(lst) > LIMITS[name]:
            raise ValidationError(f"Too many {name} (max {LIMITS[name]})")
    rejected = {"secret": 0, "pii_redacted": 0, "bad_kind": 0, "dangling_edge": 0, "bad_edge_kind": 0}
    entities: dict[str, dict[str, Any]] = {}
    for i, raw in enumerate(ents_in):
        if not isinstance(raw, dict):
            raise ValidationError(f"entities[{i}] must be an object")
        if "value" in raw or "body" in raw:
            raise ValidationError(f"entities[{i}]: 'value'/'body' is not allowed (structure only)")
        key = str(raw.get("key") or "").strip()
        if not key or len(key) > LIMITS["qualified_name"]:
            raise ValidationError(f"entities[{i}]: key is required (max {LIMITS['qualified_name']} chars)")
        kind = str(raw.get("kind") or "")
        if kind not in ENTITY_KINDS:
            rejected["bad_kind"] += 1
            continue
        line = raw.get("line")
        e = {
            "qualified_name": key,
            "name": str(raw.get("name") or key)[: LIMITS["name"]],
            "kind": kind,
            "path": str(raw.get("path") or "").replace("\\", "/")[: LIMITS["path"]],
            "line": int(line) if isinstance(line, int) and 0 < line < 10_000_000 else None,
            "signature": str(raw.get("signature") or "")[: LIMITS["signature"]],
            "attrs": _clean_attrs(raw.get("attrs"), f"entities[{i}]"),
            "content_hash": str(raw.get("hash") or "")[:80],
        }
        if any(looks_secret(s) for s in _strings_of(e) if s):
            rejected["secret"] += 1
            continue
        for f in ("name", "signature", "path"):
            red, hits = redact_pii(e[f])
            if hits:
                e[f] = red
                rejected["pii_redacted"] += 1
        entities[key] = e
    edges: dict[tuple[str, str, str], dict[str, Any]] = {}
    for i, raw in enumerate(edges_in):
        if not isinstance(raw, dict):
            raise ValidationError(f"edges[{i}] must be an object")
        kind = str(raw.get("kind") or "")
        if kind not in EDGE_KINDS:
            rejected["bad_edge_kind"] += 1
            continue
        label = str(raw.get("confidence_label") or "EXTRACTED").upper()
        if label not in CONFIDENCE:
            raise ValidationError(f"edges[{i}]: confidence_label must be EXTRACTED, INFERRED or AMBIGUOUS")
        conf = raw.get("confidence")
        conf = float(conf) if isinstance(conf, (int, float)) and 0 <= conf <= 1 else CONFIDENCE[label]
        src, dst = str(raw.get("src") or ""), str(raw.get("dst") or "")
        if not src or not dst:
            raise ValidationError(f"edges[{i}]: src and dst are required")
        attrs = _clean_attrs(raw.get("attrs"), f"edges[{i}]")
        if any(looks_secret(v) for v in attrs.values() if isinstance(v, str)):
            rejected["secret"] += 1
            continue
        edges[(src, dst, kind)] = {"src": src, "dst": dst, "kind": kind, "confidence_label": label,
                                   "confidence": conf, "attrs": attrs}
    comms = []
    for i, raw in enumerate(comms_in):
        if not isinstance(raw, dict) or not raw.get("key"):
            raise ValidationError(f"communities[{i}]: key is required")
        label = str(raw.get("label") or "")[:120]
        if looks_secret(label):
            label = ""
        comms.append({"key": str(raw["key"])[:120], "label": redact_pii(label)[0],
                      "size": int(raw.get("size") or 0), "god_nodes": [str(x) for x in (raw.get("god_nodes") or [])][:20]})
    changes = []
    for i, raw in enumerate(changes_in):
        if not isinstance(raw, dict) or raw.get("change") not in ("added", "modified", "removed") or not raw.get("path"):
            raise ValidationError(f"file_changes[{i}]: path and change (added/modified/removed) are required")
        changes.append({"path": redact_pii(str(raw["path"]).replace("\\", "/")[: LIMITS["path"]])[0],
                        "change": raw["change"], "old_hash": str(raw.get("old_hash") or "")[:80],
                        "new_hash": str(raw.get("new_hash") or "")[:80]})
    indexer = payload.get("indexer") if isinstance(payload.get("indexer"), dict) else {}
    indexer = {k: str(v)[:80] for k, v in list(indexer.items())[:8]}
    return {"mode": mode, "snapshot_id": str(payload.get("snapshot_id") or "")[:80], "entities": entities,
            "edges": list(edges.values()), "communities": comms, "file_changes": changes, "indexer": indexer,
            "rejected": rejected}


def _j(v: Any) -> Any:
    return v.isoformat() if hasattr(v, "isoformat") else v


class CodeGraphMixin:
    def _code_source(self, conn: Any, project: str, name: str, *, create: bool, actor: User | None,
                     root_label: str = "") -> dict[str, Any] | None:
        row = conn.execute("SELECT * FROM code_sources WHERE project = %s AND name = %s", (project, name)).fetchone()
        if row is None and create:
            row = conn.execute(
                "INSERT INTO code_sources (project, name, root_label, created_by) VALUES (%s, %s, %s, %s) RETURNING *",
                (project, name, root_label[:200], actor.id if actor else None)).fetchone()
        return dict(row) if row else None

    def code_ingest(self, project: str, source: str, payload: Any, *, actor: User, trigger: str = "manual",
                    root_label: str = "") -> dict[str, Any]:
        """Validate and upsert one indexer payload into ``project`` (needs write on the space)."""
        self.require_project_access(actor, project, "write")  # type: ignore[attr-defined]
        source = (source or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,79}", source):
            raise ValidationError("Source name: 1-80 letters, digits, '.', '_' or '-'")
        if self.get_project_by_name(project) is None:  # type: ignore[attr-defined]
            raise KeyError(f"Space '{project}' not found")
        v = validate_payload(payload)
        with self.connect() as conn:  # type: ignore[attr-defined]
            src = self._code_source(conn, project, source, create=True, actor=actor, root_label=root_label)
            assert src is not None
            sid = src["id"]
            busy = conn.execute("SELECT id FROM code_index_runs WHERE source_id = %s AND status = 'running' "
                                "AND started_at > NOW() - INTERVAL '30 minutes'", (sid,)).fetchone()
            if busy:
                raise ValidationError("An ingest for this source is already running")
            run_id = conn.execute(
                "INSERT INTO code_index_runs (source_id, snapshot_id, mode, trigger, indexer, started_by) "
                "VALUES (%s, %s, %s, %s, %s::jsonb, %s) RETURNING id",
                (sid, v["snapshot_id"], v["mode"], trigger[:40], json.dumps(v["indexer"]), actor.id)).fetchone()["id"]
            conn.commit()
        try:
            counts = self._code_apply(project, sid, run_id, v)
        except Exception as exc:
            with self.connect() as conn:  # type: ignore[attr-defined]
                conn.execute("UPDATE code_index_runs SET status = 'error', error = %s, finished_at = NOW() WHERE id = %s",
                             (type(exc).__name__, run_id))
            raise
        counts.update({f"rejected_{k}": n for k, n in v["rejected"].items() if n})
        with self.connect() as conn:  # type: ignore[attr-defined]
            conn.execute("UPDATE code_index_runs SET status = 'done', counts = %s::jsonb, finished_at = NOW() WHERE id = %s",
                         (json.dumps(counts), run_id))
            conn.execute("UPDATE code_sources SET last_snapshot_id = %s, last_run_id = %s, last_run_at = NOW(), "
                         "updated_at = NOW() WHERE id = %s", (v["snapshot_id"], run_id, sid))
        self.write_audit(action="code_graph.ingest", user=actor, project=project,  # type: ignore[attr-defined]
                         target_type="code_source", target_id=str(sid),
                         detail={"run_id": run_id, "mode": v["mode"], "entities": counts.get("entities", 0),
                                  "edges": counts.get("edges", 0)})
        return {"run_id": run_id, "source_id": sid, "source": source, "space": project, "mode": v["mode"],
                "snapshot_id": v["snapshot_id"], "counts": counts}

    def _code_apply(self, project: str, sid: int, run_id: int, v: dict[str, Any]) -> dict[str, Any]:
        ents = list(v["entities"].values())
        counts: dict[str, Any] = {"entities": len(ents)}
        with self.connect() as conn:  # type: ignore[attr-defined]
            conn.execute("CREATE TEMP TABLE _ce (qualified_name TEXT, name TEXT, kind TEXT, path TEXT, line INT, "
                         "signature TEXT, attrs JSONB, content_hash TEXT) ON COMMIT DROP")
            with conn.cursor().copy("COPY _ce FROM STDIN") as cp:
                for e in ents:
                    cp.write_row((e["qualified_name"], e["name"], e["kind"], e["path"], e["line"], e["signature"],
                                  json.dumps(e["attrs"]), e["content_hash"]))
            prev = {r["qualified_name"]: (r["content_hash"], r["path"], r["removed_at"] is None) for r in conn.execute(
                "SELECT qualified_name, content_hash, path, removed_at FROM code_entities WHERE source_id = %s", (sid,))}
            added = sum(1 for e in ents if e["qualified_name"] not in prev or not prev[e["qualified_name"]][2])
            changed = sum(1 for e in ents if e["qualified_name"] in prev and prev[e["qualified_name"]][2]
                          and e["content_hash"] and prev[e["qualified_name"]][0] != e["content_hash"])
            conn.execute(
                """
                INSERT INTO code_entities (source_id, project, qualified_name, name, kind, path, line, signature, attrs,
                                           content_hash, last_seen_run)
                SELECT %s, %s, qualified_name, name, kind, path, line, signature, attrs, content_hash, %s FROM _ce
                ON CONFLICT (source_id, qualified_name) DO UPDATE SET
                  name = EXCLUDED.name, kind = EXCLUDED.kind, path = EXCLUDED.path, line = EXCLUDED.line,
                  signature = EXCLUDED.signature, attrs = EXCLUDED.attrs, content_hash = EXCLUDED.content_hash,
                  last_seen_run = EXCLUDED.last_seen_run, removed_at = NULL,
                  updated_at = CASE WHEN code_entities.content_hash IS DISTINCT FROM EXCLUDED.content_hash
                                      OR code_entities.removed_at IS NOT NULL THEN NOW() ELSE code_entities.updated_at END
                """, (sid, project, run_id))
            counts["entities_added"] = added
            counts["entities_changed"] = changed
            ids = {r["qualified_name"]: r["id"] for r in conn.execute(
                "SELECT id, qualified_name FROM code_entities WHERE source_id = %s AND removed_at IS NULL", (sid,))}
            conn.execute("CREATE TEMP TABLE _cd (src_id BIGINT, dst_id BIGINT, kind TEXT, confidence_label TEXT, "
                         "confidence REAL, attrs JSONB) ON COMMIT DROP")
            dangling = 0
            with conn.cursor().copy("COPY _cd FROM STDIN") as cp:
                for e in v["edges"]:
                    s, d = ids.get(e["src"]), ids.get(e["dst"])
                    if s is None or d is None:
                        dangling += 1
                        continue
                    cp.write_row((s, d, e["kind"], e["confidence_label"], e["confidence"], json.dumps(e["attrs"])))
            n_edges = conn.execute(
                """
                INSERT INTO code_edges (source_id, project, src_id, dst_id, kind, confidence_label, confidence, attrs,
                                        last_seen_run)
                SELECT DISTINCT ON (src_id, dst_id, kind) %s, %s, src_id, dst_id, kind, confidence_label, confidence,
                       attrs, %s FROM _cd
                ON CONFLICT (src_id, dst_id, kind) DO UPDATE SET confidence_label = EXCLUDED.confidence_label,
                  confidence = EXCLUDED.confidence, attrs = EXCLUDED.attrs, last_seen_run = EXCLUDED.last_seen_run,
                  removed_at = NULL
                """, (sid, project, run_id)).rowcount
            counts["edges"] = n_edges
            if dangling:
                counts["edges_dangling"] = dangling
            # removals: full = everything not seen; incremental = unseen items in touched paths
            touched = sorted({c["path"] for c in v["file_changes"]})
            if v["mode"] == "full":
                gone = conn.execute(
                    "UPDATE code_entities SET removed_at = NOW() WHERE source_id = %s AND removed_at IS NULL "
                    "AND last_seen_run IS DISTINCT FROM %s RETURNING id", (sid, run_id)).fetchall()
                conn.execute("UPDATE code_edges SET removed_at = NOW() WHERE source_id = %s AND removed_at IS NULL "
                             "AND last_seen_run IS DISTINCT FROM %s", (sid, run_id))
            else:
                gone = conn.execute(
                    "UPDATE code_entities SET removed_at = NOW() WHERE source_id = %s AND removed_at IS NULL "
                    "AND path = ANY(%s) AND last_seen_run IS DISTINCT FROM %s RETURNING id",
                    (sid, touched, run_id)).fetchall()
                conn.execute(
                    "UPDATE code_edges e SET removed_at = NOW() FROM code_entities s WHERE e.src_id = s.id "
                    "AND e.source_id = %s AND e.removed_at IS NULL AND s.path = ANY(%s) "
                    "AND e.last_seen_run IS DISTINCT FROM %s", (sid, touched, run_id))
            gone_ids = [r["id"] for r in gone]
            conn.execute("UPDATE code_edges SET removed_at = NOW() WHERE removed_at IS NULL "
                         "AND (src_id = ANY(%s) OR dst_id = ANY(%s))", (gone_ids, gone_ids))
            counts["entities_removed"] = len(gone_ids)
            # staleness: refs to removed entities, or to entities in modified/removed files
            changed_paths = sorted({c["path"] for c in v["file_changes"] if c["change"] in ("modified", "removed")})
            stale = conn.execute(
                """
                UPDATE memory_code_refs r SET stale = TRUE,
                  stale_reason = CASE WHEN ce.removed_at IS NOT NULL THEN 'entity removed' ELSE 'file changed' END
                FROM code_entities ce WHERE ce.id = r.entity_id AND ce.source_id = %s AND NOT r.stale
                  AND (ce.id = ANY(%s) OR ce.path = ANY(%s))
                """, (sid, gone_ids, changed_paths)).rowcount
            counts["refs_marked_stale"] = stale
            # communities (replace per run)
            if v["communities"]:
                for c in v["communities"]:
                    gods = [ids[g] for g in c["god_nodes"] if g in ids]
                    conn.execute(
                        "INSERT INTO code_communities (source_id, project, community_key, label, size, god_node_ids, "
                        "last_seen_run) VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (source_id, community_key) DO "
                        "UPDATE SET label = EXCLUDED.label, size = EXCLUDED.size, god_node_ids = EXCLUDED.god_node_ids, "
                        "last_seen_run = EXCLUDED.last_seen_run",
                        (sid, project, c["key"], c["label"], c["size"], gods, run_id))
                if v["mode"] == "full":
                    conn.execute("DELETE FROM code_communities WHERE source_id = %s AND last_seen_run IS DISTINCT FROM %s",
                                 (sid, run_id))
                counts["communities"] = len(v["communities"])
            if v["file_changes"]:
                with conn.cursor().copy("COPY code_file_changes (run_id, source_id, path, change, old_hash, new_hash) "
                                        "FROM STDIN") as cp:
                    for c in v["file_changes"]:
                        cp.write_row((run_id, sid, c["path"], c["change"], c["old_hash"], c["new_hash"]))
                counts["file_changes"] = len(v["file_changes"])
        return counts

    def code_source_status(self, project: str, *, user: User) -> dict[str, Any]:
        """Sources in a space with live entity/edge counts and the last runs (needs read on the space)."""
        self.require_project_access(user, project, "read")  # type: ignore[attr-defined]
        with self.connect() as conn:  # type: ignore[attr-defined]
            srcs = conn.execute("SELECT * FROM code_sources WHERE project = %s ORDER BY name", (project,)).fetchall()
            out = []
            for s in srcs:
                kinds = conn.execute("SELECT kind, COUNT(*) n FROM code_entities WHERE source_id = %s AND removed_at IS NULL "
                                     "GROUP BY kind ORDER BY 2 DESC", (s["id"],)).fetchall()
                n_edges = conn.execute("SELECT COUNT(*) n FROM code_edges WHERE source_id = %s AND removed_at IS NULL",
                                       (s["id"],)).fetchone()["n"]
                runs = conn.execute("SELECT id, snapshot_id, mode, trigger, status, counts, started_at, finished_at "
                                    "FROM code_index_runs WHERE source_id = %s ORDER BY id DESC LIMIT 5", (s["id"],)).fetchall()
                stale = conn.execute("SELECT COUNT(*) n FROM memory_code_refs r JOIN code_entities e ON e.id = r.entity_id "
                                     "WHERE e.source_id = %s AND r.stale", (s["id"],)).fetchone()["n"]
                out.append({"name": s["name"], "root_label": s["root_label"], "last_snapshot_id": s["last_snapshot_id"],
                            "last_run_at": _j(s["last_run_at"]), "entities": {k["kind"]: k["n"] for k in kinds},
                            "entity_total": sum(k["n"] for k in kinds), "edges": n_edges, "stale_refs": stale,
                            "runs": [{k: _j(x) for k, x in dict(r).items()} for r in runs]})
        return {"space": project, "sources": out}
