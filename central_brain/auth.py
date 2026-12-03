"""Per-user bearer-token auth for the CentralBrain server."""

from __future__ import annotations

from contextvars import ContextVar
from typing import Callable, Optional

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from central_brain.db.database import Database
from central_brain.models import User

COOKIE_NAME = "centralbrain_token"
PUBLIC_PATHS = frozenset({"/login", "/health", "/live", "/ready", "/metrics", "/sso/login", "/sso/callback"})

_current_user: ContextVar[Optional[User]] = ContextVar("current_user", default=None)


def get_current_user() -> Optional[User]:
    return _current_user.get()


def set_current_user(user: Optional[User]):
    return _current_user.set(user)


def reset_current_user(token) -> None:
    _current_user.reset(token)


def extract_token(request: Request) -> Optional[str]:
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    cookie = request.cookies.get(COOKIE_NAME)
    if cookie:
        return cookie.strip() or None
    return None


def _service_surface_allowed(request: Request) -> bool:
    """Service (bot) accounts: bearer header only, MCP and JSON API only."""
    if not request.headers.get("Authorization", "").lower().startswith("bearer "):
        return False
    path = request.url.path
    return path == "/mcp" or path.startswith("/mcp/") or path.startswith("/api/")


class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Resolve bearer/cookie token to a DB user; set request.state.user + contextvar."""

    def __init__(self, app, db: Database) -> None:
        super().__init__(app)
        self.db = db

    def _sso_user(self, request: Request) -> Optional[User]:
        """4.6.0: signed SSO session cookie (only when SSO is enabled and configured)."""
        from central_brain import sso

        uid = sso.session_user_id(request.cookies.get(sso.SESSION_COOKIE))
        if uid is None:
            return None
        user = self.db.get_user_by_id(uid)
        if user is None or user.status != "active" or user.is_service:
            return None
        return user

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        path = request.url.path
        if path in PUBLIC_PATHS or path.startswith("/static"):
            request.state.user = None
            return await call_next(request)

        provided = extract_token(request)
        user = self.db.get_user_by_token(provided) if provided else None
        if user is None and not request.headers.get("Authorization"):
            user = self._sso_user(request)
        if user is None:
            accept = request.headers.get("accept", "")
            if "text/html" in accept and request.method == "GET":
                return RedirectResponse(url="/login", status_code=302)
            return JSONResponse({"error": "Unauthorized"}, status_code=401)

        if user.is_service and not _service_surface_allowed(request):
            return JSONResponse(
                {"error": "Forbidden: service accounts may use only /mcp and /api with a bearer token"},
                status_code=403,
            )

        request.state.user = user
        ctx_token = set_current_user(user)
        try:
            return await call_next(request)
        finally:
            reset_current_user(ctx_token)
