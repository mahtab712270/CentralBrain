"""Wave B 4.6.0: optional OIDC SSO routes. 404 unless enabled and fully configured."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

from central_brain import sso
from central_brain.db.database import Database
from central_brain.models import User
from central_brain.web.ui import _cookie_secure, _require_user


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else ""


def find_sso_user(db: Database, email: str) -> User | None:
    """Exactly one active human user with this email, else None (never creates one)."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id FROM users WHERE lower(email) = %s AND status = 'active' AND role <> 'service'",
            (email.strip().lower(),),
        ).fetchall()
    if len(rows) != 1:
        return None
    first: Any = rows[0]
    return db.get_user_by_id(int(first["id"]))


def login_button_html() -> str:
    cfg = sso.load_config()
    if cfg is None:
        return ""
    from central_brain.web.ui import _esc

    return (
        '<div class="text-center mt-3"><div class="small text-muted mb-2">or</div>'
        f'<a class="btn btn-outline-primary w-100" href="/sso/login">{_esc(cfg.label)}</a></div>'
    )


def create_sso_routes(db: Database) -> list[Route]:
    async def sso_login(request: Request) -> Response:
        cfg = sso.load_config()
        if cfg is None:
            return PlainTextResponse("Not Found", status_code=404)
        try:
            url, tx = await run_in_threadpool(sso.begin, cfg)
        except Exception:
            return RedirectResponse("/login?error=" + quote("Single sign-on is unavailable right now."), status_code=303)
        resp = RedirectResponse(url, status_code=302)
        resp.set_cookie(sso.TX_COOKIE, tx, httponly=True, samesite="lax", secure=_cookie_secure(),
                        max_age=sso.TX_TTL, path="/sso")
        return resp

    async def sso_callback(request: Request) -> Response:
        cfg = sso.load_config()
        if cfg is None:
            return PlainTextResponse("Not Found", status_code=404)
        qp = request.query_params
        ip = _client_ip(request)

        def _deny(reason: str) -> Response:
            db.write_audit(action="sso.denied", ip=ip, detail={"reason": reason[:120]})
            resp = RedirectResponse("/login?error=" + quote(reason), status_code=303)
            resp.delete_cookie(sso.TX_COOKIE, path="/sso")
            return resp

        if qp.get("error"):
            return _deny("The identity provider refused the sign-in.")
        try:
            claims = await run_in_threadpool(
                lambda: sso.finish(cfg, code=qp.get("code", ""), state=qp.get("state", ""),
                                   tx_cookie=request.cookies.get(sso.TX_COOKIE))
            )
        except sso.SsoError as exc:
            return _deny(str(exc))
        except Exception:
            return _deny("Single sign-on failed.")
        user = await run_in_threadpool(find_sso_user, db, str(claims["email"]))
        if user is None:
            return _deny("No active CentralBrain account matches this email. Ask an admin.")
        db.write_audit(action="sso.login", user=user, ip=ip, detail={"issuer": cfg.issuer})
        resp = RedirectResponse("/memories", status_code=303)
        resp.delete_cookie(sso.TX_COOKIE, path="/sso")
        resp.set_cookie(sso.SESSION_COOKIE, sso.make_session(cfg, user.id), httponly=True, samesite="lax",
                        secure=_cookie_secure(), max_age=cfg.session_hours * 3600)
        return resp

    async def api_sso_status(request: Request) -> Response:
        user = _require_user(request)
        if not user.is_org_admin:
            return JSONResponse({"error": "Forbidden"}, status_code=403)
        return JSONResponse(sso.status())

    return [
        Route("/sso/login", sso_login, methods=["GET"]),
        Route("/sso/callback", sso_callback, methods=["GET"]),
        Route("/api/sso/status", api_sso_status, methods=["GET"]),
    ]
