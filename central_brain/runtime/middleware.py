"""Request-id, metrics, JSON request log, and rate limiting."""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from central_brain.models import hash_token
from central_brain.runtime.metrics import incr, observe_seconds
from central_brain.runtime.ratelimit import RateLimiter

logger = logging.getLogger("central_brain.http")

_SKIP_LOG_PATHS = frozenset({"/health", "/live", "/ready", "/metrics"})


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip() or "unknown"
    return request.client.host if request.client else "unknown"


def _identity(request: Request) -> str:
    from central_brain.auth import extract_token

    token = extract_token(request)
    if token:
        return "tok:" + hash_token(token)[:16]
    return "ip:" + _client_ip(request)


def _bucket(path: str) -> str | None:
    if path == "/login" or path.startswith("/login?"):
        return "login"
    if path == "/mcp" or path.startswith("/mcp/"):
        return "mcp"
    if path.startswith("/api"):
        return "api"
    return None


class RuntimeMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, limiter: RateLimiter | None = None) -> None:
        super().__init__(app)
        self.limiter = limiter or RateLimiter()

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
        request.state.request_id = request_id
        path = request.url.path
        bucket = _bucket(path)
        if bucket and path not in _SKIP_LOG_PATHS:
            allowed, count, limit = self.limiter.hit(bucket, _identity(request))
            if not allowed:
                incr("centralbrain_rate_limited_total", 1, bucket=bucket)
                logger.warning(
                    "rate limit exceeded",
                    extra={
                        "request_id": request_id,
                        "route": path,
                        "status": 429,
                    },
                )
                return JSONResponse(
                    {
                        "error": "Rate limit exceeded",
                        "bucket": bucket,
                        "limit_per_min": limit,
                        "count": count,
                    },
                    status_code=429,
                    headers={"Retry-After": "60", "X-Request-ID": request_id},
                )

        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            duration = time.perf_counter() - started
            incr("centralbrain_requests_total", 1, route=path, method=request.method, status="500")
            observe_seconds("centralbrain_request_duration_seconds", duration, route=path)
            raise
        duration = time.perf_counter() - started
        status = getattr(response, "status_code", 500)
        incr(
            "centralbrain_requests_total",
            1,
            route=path if path in _SKIP_LOG_PATHS or path.startswith("/api") or path in {"/login", "/mcp"} else "other",
            method=request.method,
            status=str(status),
        )
        observe_seconds("centralbrain_request_duration_seconds", duration, route=path)
        response.headers["X-Request-ID"] = request_id
        if path not in _SKIP_LOG_PATHS:
            user = getattr(request.state, "user", None)
            logger.info(
                "request",
                extra={
                    "request_id": request_id,
                    "user_id": getattr(user, "id", None),
                    "route": path,
                    "method": request.method,
                    "status": status,
                    "duration_ms": round(duration * 1000, 2),
                },
            )
        return response
