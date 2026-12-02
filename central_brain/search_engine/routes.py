"""Web UI + JSON API routes for Search Engine (separate package)."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Iterator

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from central_brain.db.database import Database
from central_brain.models import ForbiddenError, ValidationError
from central_brain.search_engine.brain import build_result_brain
from central_brain.search_engine.context import FILE_PREVIEW_CHARS, module_detail_dict
from central_brain.search_engine.pipeline import iter_search_engine_events, run_search_engine
from central_brain.search_engine.schema import ensure_schema
from central_brain.search_engine.store import get_log, hydrate_log_result, list_logs
from central_brain.web.ui import (
    _base,
    _esc,
    _project_field,
    _require_user,
)

logger = logging.getLogger(__name__)
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


def _render(name: str, **ctx: Any) -> str:
    text = (TEMPLATES_DIR / name).read_text(encoding="utf-8")
    for key, value in ctx.items():
        text = text.replace("{{" + key + "}}", str(value))
    return text


def _history_block(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return '<div class="se-ref-empty mb-0">No logged Q&amp;A for this project yet.</div>'
    parts = [
        '<div class="table-responsive"><table class="table table-hover align-middle mb-0">'
        "<thead><tr>"
        "<th>When</th><th>Question</th><th>Answer</th><th>Status</th>"
        "<th>Memories</th><th>Modules</th><th>Source</th>"
        "</tr></thead><tbody>"
    ]
    for r in rows:
        mems = ", ".join(f"#{i}" for i in (r.get("supporting_memory_ids") or [])[:8]) or "—"
        mods = ", ".join(f"#{i}" for i in (r.get("supporting_module_ids") or [])[:8]) or "—"
        status = (
            '<span class="se-pill se-pill-ok">Grounded</span>'
            if r.get("grounded")
            else '<span class="se-pill se-pill-warn">Ungrounded</span>'
        )
        q = (r.get("question") or "")[:120]
        a = (r.get("answer") or "")[:140]
        parts.append(
            f'<tr class="se-history-row" data-se-log-id="{_esc(r.get("id"))}" '
            'role="button" tabindex="0" title="Load this Q&amp;A into Latest result">'
            f"<td class=\"small text-nowrap text-muted\">{_esc(r.get('created_at'))}</td>"
            f"<td class=\"se-history-q\">{_esc(q)}</td>"
            f"<td class=\"se-history-a\">{_esc(a)}</td>"
            f"<td>{status}</td>"
            f"<td class=\"small\">{_esc(mems)}</td>"
            f"<td class=\"small\">{_esc(mods)}</td>"
            f"<td><span class=\"se-pill se-pill-muted\">{_esc(r.get('source'))}</span></td>"
            "</tr>"
        )
    parts.append("</tbody></table></div>")
    return "".join(parts)


def _normalize_source(raw: Any, default: str = "api") -> str:
    source = str(raw or default).strip().lower()
    if source not in ("mcp", "ui", "api"):
        return default
    return source


def _sse_format(event: str, data: dict[str, Any]) -> bytes:
    payload = json.dumps(data, ensure_ascii=False, default=str)
    return f"event: {event}\ndata: {payload}\n\n".encode("utf-8")


def create_search_engine_routes(db: Database) -> list[Route]:
    ensure_schema(db)

    async def search_engine_get(request: Request) -> Response:
        user = _require_user(request)
        project = request.query_params.get("project", "").strip()

        history: list[dict[str, Any]] = []
        if project:
            try:
                history = list_logs(db, user=user, project=project, limit=20)
            except (ForbiddenError, ValidationError):
                history = []

        body = _render(
            "search_engine.html",
            project_field=_project_field(
                user, db, project, html_id="search_engine_project"
            ),
            history_block=_history_block(history) if project else (
                '<div class="se-ref-empty mb-0">Select a project to load recent Q&amp;A.</div>'
            ),
        )
        return HTMLResponse(
            _base(
                "Search Engine",
                body,
                user=user,
                path="/search-engine",
            )
        )

    async def api_search_engine(request: Request) -> Response:
        user = getattr(request.state, "user", None)
        if user is None:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "Invalid JSON"}, status_code=400)
        project = str(body.get("project") or "")
        question = str(body.get("question") or "")
        source = _normalize_source(body.get("source"), "api")
        include_history = bool(body.get("include_history"))
        try:
            result = run_search_engine(
                db=db,
                user=user,
                project=project,
                question=question,
                source=source,
            )
            if result.get("stop_reason") == "forbidden":
                return JSONResponse(
                    {"error": "; ".join(result.get("errors") or ["Forbidden"])},
                    status_code=403,
                )
            if result.get("stop_reason") == "invalid_request":
                return JSONResponse(
                    {"error": "; ".join(result.get("errors") or ["Invalid request"])},
                    status_code=400,
                )
            result["supporting_memory_ids"] = [
                m.get("id") for m in (result.get("supporting_memories") or []) if m.get("id")
            ]
            result["supporting_module_ids"] = [
                m.get("id") for m in (result.get("supporting_modules") or []) if m.get("id")
            ]
            if include_history and result.get("project"):
                try:
                    result["history"] = list_logs(
                        db, user=user, project=str(result["project"]), limit=20
                    )
                except (ForbiddenError, ValidationError):
                    result["history"] = []
            return JSONResponse(result)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_search_engine_stream(request: Request) -> Response:
        """ChatGPT-style SSE: stage / partial / delta / done / error."""
        user = getattr(request.state, "user", None)
        if user is None:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "Invalid JSON"}, status_code=400)
        project = str(body.get("project") or "")
        question = str(body.get("question") or "")
        source = _normalize_source(body.get("source"), "ui")
        include_history = bool(body.get("include_history", True))

        def event_gen() -> Iterator[bytes]:
            final: dict[str, Any] | None = None
            try:
                for event, data in iter_search_engine_events(
                    db=db,
                    user=user,
                    project=project,
                    question=question,
                    source=source,
                ):
                    if event == "done" and isinstance(data, dict):
                        data["supporting_memory_ids"] = [
                            m.get("id")
                            for m in (data.get("supporting_memories") or [])
                            if m.get("id")
                        ]
                        data["supporting_module_ids"] = [
                            m.get("id")
                            for m in (data.get("supporting_modules") or [])
                            if m.get("id")
                        ]
                        if include_history and data.get("project"):
                            try:
                                data["history"] = list_logs(
                                    db,
                                    user=user,
                                    project=str(data["project"]),
                                    limit=20,
                                )
                            except (ForbiddenError, ValidationError):
                                data["history"] = []
                        final = data
                    if event == "error" and isinstance(data, dict):
                        nested = data.get("result")
                        if isinstance(nested, dict) and nested.get("stop_reason") in (
                            "invalid_request",
                            "forbidden",
                        ):
                            # Still emit error for UI; status handled client-side
                            pass
                    yield _sse_format(event, data if isinstance(data, dict) else {"data": data})
                if final is None:
                    yield _sse_format(
                        "error",
                        {"error": "Stream ended without a result", "stop_reason": "error"},
                    )
            except Exception as exc:
                logger.exception("search_engine stream failed: %s", exc)
                yield _sse_format(
                    "error",
                    {
                        "error": "Search Engine request failed",
                        "stop_reason": "error",
                    },
                )

        return StreamingResponse(
            event_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    async def api_search_engine_history(request: Request) -> Response:
        user = getattr(request.state, "user", None)
        if user is None:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        project = request.query_params.get("project", "").strip()
        try:
            limit = int(request.query_params.get("limit") or 20)
        except ValueError:
            limit = 20
        if not project:
            return JSONResponse({"logs": []})
        try:
            logs = list_logs(db, user=user, project=project, limit=limit)
            return JSONResponse({"project": project, "logs": logs})
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_search_engine_memory(request: Request) -> Response:
        """AJAX: load one memory for the Search Engine info modal."""
        user = getattr(request.state, "user", None)
        if user is None:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        memory_id = int(request.path_params["memory_id"])
        try:
            mem = db.require_memory_access(user, memory_id)
            return JSONResponse({"memory": mem.to_dict()})
        except KeyError:
            return JSONResponse(
                {"error": f"Memory {memory_id} not found"}, status_code=404
            )
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_search_engine_module(request: Request) -> Response:
        """AJAX: module metadata + truncated file bodies for the info modal."""
        user = getattr(request.state, "user", None)
        if user is None:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        module_id = int(request.path_params["module_id"])
        try:
            mod = db.require_module_access(user, module_id)
            files = db.list_module_files(module_id)
            payload = module_detail_dict(
                {
                    **mod.to_dict(),
                    "files": [
                        {
                            "id": f.id,
                            "path": f.path,
                            "kind": f.kind,
                            "content": (f.content or "")[:FILE_PREVIEW_CHARS],
                        }
                        for f in files[:40]
                    ],
                }
            )
            return JSONResponse({"module": payload})
        except KeyError:
            return JSONResponse(
                {"error": f"Module {module_id} not found"}, status_code=404
            )
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_search_engine_log(request: Request) -> Response:
        """AJAX: hydrate a saved Q&A log into a Latest-result payload (no re-RAG)."""
        user = getattr(request.state, "user", None)
        if user is None:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        log_id = int(request.path_params["log_id"])
        try:
            log = get_log(db, log_id, user=user)
            if log is None:
                return JSONResponse(
                    {"error": f"Log {log_id} not found"}, status_code=404
                )
            return JSONResponse(hydrate_log_result(db, log, user=user))
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_search_engine_brain(request: Request) -> Response:
        """AJAX: scoped memory brain around supporting memory IDs."""
        user = getattr(request.state, "user", None)
        if user is None:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        project = request.query_params.get("project", "").strip()
        ids_raw = request.query_params.get("ids", "").strip()
        try:
            expand = int(request.query_params.get("expand") or 1)
        except ValueError:
            expand = 1
        seed_ids: list[int] = []
        for part in ids_raw.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                seed_ids.append(int(part))
            except ValueError:
                continue
        if not project:
            return JSONResponse({"error": "project is required"}, status_code=400)
        try:
            payload = build_result_brain(
                db,
                user=user,
                project=project,
                seed_ids=seed_ids,
                expand_hops=expand,
            )
            return JSONResponse(payload)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    return [
        Route("/search-engine", search_engine_get, methods=["GET"]),
        Route("/api/search-engine", api_search_engine, methods=["POST"]),
        Route("/api/search-engine/stream", api_search_engine_stream, methods=["POST"]),
        Route("/api/search-engine/history", api_search_engine_history, methods=["GET"]),
        Route(
            "/api/search-engine/memory/{memory_id:int}",
            api_search_engine_memory,
            methods=["GET"],
        ),
        Route(
            "/api/search-engine/module/{module_id:int}",
            api_search_engine_module,
            methods=["GET"],
        ),
        Route(
            "/api/search-engine/logs/{log_id:int}",
            api_search_engine_log,
            methods=["GET"],
        ),
        Route("/api/search-engine/brain", api_search_engine_brain, methods=["GET"]),
    ]
