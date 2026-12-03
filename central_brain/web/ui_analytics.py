"""Wave B 4.5.0: admin analytics dashboard (aggregates only)."""

from __future__ import annotations

from typing import Any

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from central_brain.db.database import Database
from central_brain.models import ForbiddenError
from central_brain.web.ui import _base, _esc, _require_user


def _days(request: Request) -> int:
    try:
        return int(request.query_params.get("days") or 30)
    except ValueError:
        return 30


def _table(title: str, rows: list[dict[str, Any]], cols: list[tuple[str, str]]) -> str:
    head = "".join(f"<th>{_esc(c[1])}</th>" for c in cols)
    body = "".join("<tr>" + "".join(f"<td>{_esc(r.get(c[0], ''))}</td>" for c in cols) + "</tr>" for r in rows)
    body = body or f'<tr><td colspan="{len(cols)}">No data.</td></tr>'
    return (f'<div class="col-lg-6 mb-3"><div class="card shadow h-100"><div class="card-body">'
            f'<h3 class="h6">{_esc(title)}</h3><table class="table table-sm small mb-0"><thead><tr>{head}</tr>'
            f"</thead><tbody>{body}</tbody></table></div></div></div>")


def create_analytics_routes(db: Database) -> list[Route]:
    async def api_analytics(request: Request) -> Response:
        user = _require_user(request)
        try:
            return JSONResponse(await run_in_threadpool(lambda: db.analytics_summary(user, days=_days(request))))
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

    async def analytics_page(request: Request) -> Response:
        user = _require_user(request)
        try:
            s = await run_in_threadpool(lambda: db.analytics_summary(user, days=_days(request)))
        except ForbiddenError as exc:
            return HTMLResponse(_base("Forbidden", f'<div class="alert alert-danger">{_esc(exc)}</div>', user=user),
                                status_code=403)
        stat = "".join(
            f'<div class="col-md-2 mb-3"><div class="card shadow"><div class="card-body py-2">'
            f'<div class="small text-muted">{_esc(k)}</div><div class="h5 mb-0">{_esc(v)}</div></div></div></div>'
            for k, v in (("Questions", s["searches"]), ("I don't know", s["abstained"]),
                         ("Abstain rate", f'{s["abstain_rate"] * 100:.1f}%'), ("People", s["people"]),
                         ("p95 latency", f'{s["latency_ms_p95"]} ms'), ("Errors", s["errors"]))
        )
        cols = [("key", "Name"), ("searches", "Questions"), ("abstained", "I don't know"), ("abstain_rate", "Rate")]
        body = (
            f'<form class="mb-3" method="get"><label class="small me-2">Window (days)</label>'
            f'<input name="days" type="number" min="1" max="365" value="{s["days"]}" class="form-control form-control-sm d-inline-block" style="width:6rem">'
            ' <button class="btn btn-sm btn-outline-primary">Apply</button>'
            '<span class="small text-muted ms-3">Aggregates only. Question text, emails and snippets are never shown.</span></form>'
            f'<div class="row">{stat}</div><div class="row">'
            + _table("Unanswered topics (words in 3+ unanswered questions from 2+ people)", s["gaps"],
                     [("topic", "Topic"), ("searches", "Questions"), ("people", "People")])
            + _table("By space", s["by_project"], cols)
            + _table("By person", s["by_user"], cols)
            + _table("By surface", s["by_source"], cols)
            + _table("Per day", s["per_day"], [("day", "Day"), ("searches", "Questions")])
            + _table("LLM usage", s["llm"], [("purpose", "Purpose"), ("calls", "Calls"), ("tokens", "Tokens"), ("failures", "Failures")])
            + _table("Latest eval per space", s["eval"], [("project", "Space"), ("recall@5", "R@5"), ("recall@10", "R@10"), ("mrr", "MRR"), ("idk_accuracy", "IDK")])
            + "</div>"
        )
        return HTMLResponse(_base("Analytics", body, user=user))

    return [
        Route("/api/analytics", api_analytics, methods=["GET"]),
        Route("/admin/analytics", analytics_page, methods=["GET"]),
    ]
