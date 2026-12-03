"""Wave B 4.4.0: in-app notification center (page + API). No external sends."""

from __future__ import annotations

from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from central_brain.db.database import Database
from central_brain.web.ui import _base, _esc, _require_user


def _safe_href(href: str) -> str:
    return href if href.startswith("/") and not href.startswith("//") else "#"


def create_notification_routes(db: Database) -> list[Route]:
    async def api_notifications_list(request: Request) -> Response:
        user = _require_user(request)
        unread = request.query_params.get("unread", "") in {"1", "true", "yes"}
        try:
            limit = int(request.query_params.get("limit") or 50)
        except ValueError:
            return JSONResponse({"error": "limit must be an integer"}, status_code=400)
        rows = await run_in_threadpool(lambda: db.list_notifications(user, unread_only=unread, limit=limit))
        count = await run_in_threadpool(db.unread_notification_count, user)
        return JSONResponse({"count": len(rows), "unread": count, "notifications": rows})

    async def api_notification_read(request: Request) -> Response:
        user = _require_user(request)
        try:
            n = await run_in_threadpool(db.mark_notifications_read, user, int(request.path_params["notification_id"]))
            return JSONResponse({"marked": n})
        except KeyError:
            return JSONResponse({"error": "not found"}, status_code=404)

    async def api_notifications_read_all(request: Request) -> Response:
        user = _require_user(request)
        n = await run_in_threadpool(db.mark_notifications_read, user, None)
        return JSONResponse({"marked": n})

    async def notifications_page(request: Request) -> Response:
        user = _require_user(request)
        rows = await run_in_threadpool(lambda: db.list_notifications(user, limit=100))
        items = "".join(
            f'<tr class="{"" if r["read"] else "fw-bold"}"><td>{_esc(r["kind"].replace("_", " "))}</td>'
            f'<td><a href="{_esc(_safe_href(r["href"]))}">{_esc(r["title"])}</a>'
            f'<div class="small text-muted fw-normal">{_esc(r["body"])}</div></td>'
            f'<td>{_esc(r["project"])}</td><td class="small">{_esc(r["created_at"][:16])}</td><td>'
            + ("" if r["read"] else
               f'<form method="post" action="/notifications/{r["id"]}/read" class="d-inline">'
               '<button class="btn btn-sm btn-outline-secondary">Mark read</button></form>')
            + "</td></tr>"
            for r in rows
        ) or '<tr><td colspan="5">Nothing to report.</td></tr>'
        body = (
            '<div class="d-flex justify-content-between mb-2"><p class="small text-muted mb-0">'
            "In-app only. Nothing is emailed or posted.</p>"
            '<form method="post" action="/notifications/read-all"><button class="btn btn-sm btn-outline-primary">'
            "Mark all read</button></form></div>"
            '<div class="card shadow"><div class="card-body p-0"><table class="table table-sm mb-0">'
            "<thead><tr><th>Kind</th><th>Notification</th><th>Space</th><th>When</th><th></th></tr></thead>"
            f"<tbody>{items}</tbody></table></div></div>"
        )
        return HTMLResponse(_base("Notifications", body, user=user, message=request.query_params.get("message", "")))

    async def notification_read(request: Request) -> Response:
        user = _require_user(request)
        try:
            await run_in_threadpool(db.mark_notifications_read, user, int(request.path_params["notification_id"]))
        except KeyError:
            pass
        return RedirectResponse("/notifications", status_code=303)

    async def notifications_read_all(request: Request) -> Response:
        user = _require_user(request)
        await run_in_threadpool(db.mark_notifications_read, user, None)
        return RedirectResponse(f"/notifications?message={quote('All marked read')}", status_code=303)

    return [
        Route("/api/notifications", api_notifications_list, methods=["GET"]),
        Route("/api/notifications/read-all", api_notifications_read_all, methods=["POST"]),
        Route("/api/notifications/{notification_id:int}/read", api_notification_read, methods=["POST"]),
        Route("/notifications", notifications_page, methods=["GET"]),
        Route("/notifications/read-all", notifications_read_all, methods=["POST"]),
        Route("/notifications/{notification_id:int}/read", notification_read, methods=["POST"]),
    ]
