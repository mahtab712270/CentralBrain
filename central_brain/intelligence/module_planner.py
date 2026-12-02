"""AI module incorporate planner + helpers for semantic module match."""

from __future__ import annotations

import json
import logging
from typing import Any, Protocol

import httpx

from central_brain.db.database import Database
from central_brain.intelligence.llm_judge import (
    llm_api_configured,
    llm_extract_model,
    llm_timeout_sec,
    post_chat_completion,
)
from central_brain.models import User

logger = logging.getLogger(__name__)

PLAN_SYSTEM = """You plan how to incorporate a reusable feature module into a target codebase.
Reply with ONLY JSON (no markdown):
{
  "summary": "one paragraph plan",
  "file_map": [
    {"source_path": "path in module", "target_path": "suggested path in target", "action": "copy|adapt|skip", "notes": "..."}
  ],
  "adaptations": ["stack-specific changes needed"],
  "conflicts": ["likely conflicts with existing code"],
  "checklist": ["ordered steps for the agent"],
  "confidence": 0.0-1.0
}
Rules:
- Only reference file paths from the provided module file list.
- Prefer minimal invasive changes. Flag secrets/config that must be filled in.
- Do not invent files that are not listed.
"""


class ModulePlannerProtocol(Protocol):
    def plan(
        self,
        *,
        module: dict[str, Any],
        target_stack: str,
        target_notes: str,
    ) -> dict[str, Any]: ...


class LlmModulePlanner:
    def __init__(
        self,
        *,
        model: str | None = None,
        client: httpx.Client | None = None,
        timeout: float | None = None,
    ) -> None:
        self.model = model or llm_extract_model()
        self._client = client
        self.timeout = timeout if timeout is not None else llm_timeout_sec()

    def plan(
        self,
        *,
        module: dict[str, Any],
        target_stack: str,
        target_notes: str,
    ) -> dict[str, Any]:
        if not llm_api_configured():
            return {
                "ok": False,
                "error": "MEMORY_LLM_API_KEY not configured",
                "llm_planned": False,
            }
        # Cap file snippets
        files = []
        for f in (module.get("files") or [])[:40]:
            if not isinstance(f, dict):
                continue
            files.append(
                {
                    "path": f.get("path"),
                    "kind": f.get("kind"),
                    "bytes": len(str(f.get("content") or "")),
                    "preview": str(f.get("content") or "")[:400],
                }
            )
        payload = {
            "module": {
                "id": module.get("id"),
                "project": module.get("project"),
                "slug": module.get("slug"),
                "title": module.get("title"),
                "category": module.get("category"),
                "stack": module.get("stack"),
                "description": module.get("description"),
                "incorporate_notes": module.get("incorporate_notes"),
                "files": files,
            },
            "target_stack": target_stack,
            "target_notes": (target_notes or "")[:2000],
        }
        try:
            result = post_chat_completion(
                messages=[
                    {"role": "system", "content": PLAN_SYSTEM},
                    {
                        "role": "user",
                        "content": json.dumps(payload, ensure_ascii=False),
                    },
                ],
                model=self.model,
                client=self._client,
                timeout=self.timeout,
                purpose="module_plan",
                project=str(module.get("project") or ""),
            )
            parsed = result.get("parsed")
            if not isinstance(parsed, dict):
                return {"ok": False, "error": "non_object", "llm_planned": False}
            allowed_paths = {str(f.get("path")) for f in files}
            file_map = []
            for item in parsed.get("file_map") or []:
                if not isinstance(item, dict):
                    continue
                src = str(item.get("source_path") or "")
                if src and src not in allowed_paths:
                    continue
                file_map.append(
                    {
                        "source_path": src,
                        "target_path": str(item.get("target_path") or src),
                        "action": str(item.get("action") or "copy").lower(),
                        "notes": str(item.get("notes") or ""),
                    }
                )
            return {
                "ok": True,
                "llm_planned": True,
                "llm_model": result.get("model") or self.model,
                "summary": str(parsed.get("summary") or "").strip(),
                "file_map": file_map,
                "adaptations": list(parsed.get("adaptations") or []),
                "conflicts": list(parsed.get("conflicts") or []),
                "checklist": list(parsed.get("checklist") or []),
                "confidence": float(
                    parsed.get("confidence")
                    if parsed.get("confidence") is not None
                    else 0.6
                ),
            }
        except Exception as exc:
            logger.warning("module plan failed: %s", type(exc).__name__)
            return {"ok": False, "error": type(exc).__name__, "llm_planned": False}


class FakeLlmModulePlanner:
    def __init__(self, response: dict[str, Any] | None = None) -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []

    def plan(
        self,
        *,
        module: dict[str, Any],
        target_stack: str,
        target_notes: str,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "module_id": module.get("id"),
                "stack": target_stack,
                "notes": target_notes,
            }
        )
        if self.response is not None:
            out = dict(self.response)
            out.setdefault("ok", True)
            out.setdefault("llm_planned", True)
            return out
        files = module.get("files") or []
        file_map = []
        for f in files:
            if isinstance(f, dict) and f.get("path"):
                file_map.append(
                    {
                        "source_path": f["path"],
                        "target_path": f["path"],
                        "action": "copy",
                        "notes": "fake plan",
                    }
                )
        return {
            "ok": True,
            "llm_planned": True,
            "llm_model": "fake-planner",
            "summary": f"Copy module into {target_stack or 'target'} stack.",
            "file_map": file_map,
            "adaptations": ["Adjust imports for target package layout"],
            "conflicts": [],
            "checklist": ["Review incorporate_notes", "Copy files", "Run tests"],
            "confidence": 0.8,
        }


def plan_module_incorporate(
    db: Database,
    module_id: int,
    *,
    user: User | None = None,
    target_stack: str = "",
    target_notes: str = "",
    planner: ModulePlannerProtocol | None = None,
) -> dict[str, Any]:
    """Load module export and produce an LLM incorporate plan (read-only)."""
    export = db.get_module_export(int(module_id), user=user)
    engine = planner or LlmModulePlanner()
    plan = engine.plan(
        module=export,
        target_stack=target_stack or str(export.get("stack") or ""),
        target_notes=target_notes,
    )
    return {
        "module_id": int(module_id),
        "module": {
            "id": export.get("id"),
            "project": export.get("project"),
            "slug": export.get("slug"),
            "title": export.get("title"),
            "stack": export.get("stack"),
        },
        "plan": plan,
    }
