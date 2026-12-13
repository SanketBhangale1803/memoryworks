"""API body caps and sliding-window rate limits, shared through Redis when configured."""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from collections import defaultdict, deque
from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.core import shared_state
from app.core.config import settings

logger = logging.getLogger(__name__)

# Paths excluded from rate limiting: cheap health/config surfaces that
# orchestrators and IDE extensions poll aggressively.
RATE_LIMIT_EXEMPT_PATHS = {
    "/api/health",
    "/api/health/graph",
    "/api/models",
    "/api/platforms",
    "/api/auth/providers",
}

_BODY_LIMIT_EXEMPT_PREFIXES = (
    # Large artifacts are streamed through python-multipart with its own
    # per-file caps; the guard only polices buffered JSON bodies.
    "/api/ingest/file",
    "/api/ingest/github",
)


class SlidingWindowLimiter:
    """Fixed-key sliding window. Bounded memory: stale buckets are evicted."""

    def __init__(self, max_keys: int = 10_000):
        self._calls: dict[str, deque[float]] = defaultdict(deque)
        self._max_keys = max_keys

    def check(self, key: str, limit: int, window_seconds: int) -> tuple[bool, int]:
        """Return (allowed, retry_after_seconds)."""
        now = time.monotonic()
        calls = self._calls[key]
        while calls and calls[0] <= now - window_seconds:
            calls.popleft()
        if len(calls) >= limit:
            retry_after = int(max(1, calls[0] + window_seconds - now))
            return False, retry_after
        if len(self._calls) > self._max_keys:
            self._evict(now, window_seconds)
        calls.append(now)
        return True, 0

    def _evict(self, now: float, window_seconds: int) -> None:
        stale = [
            key
            for key, calls in self._calls.items()
            if not calls or calls[-1] <= now - window_seconds
        ]
        for key in stale:
            del self._calls[key]
        if len(self._calls) > self._max_keys:
            self._calls.clear()


class APIGuardMiddleware(BaseHTTPMiddleware):
    def __init__(self, app):  # noqa: ANN001
        super().__init__(app)
        self._db = shared_state.client()
        # Always kept: the limiter when Redis is off, the fallback when it fails.
        self._local = SlidingWindowLimiter()
        self._shared = shared_state.RedisWindow(self._db) if self._db is not None else None
        self._warned_at = float("-inf")

    async def dispatch(self, request: Request, call_next) -> Response:  # noqa: ANN001
        path = request.url.path
        if not path.startswith("/api"):
            return await call_next(request)

        # 1. Body-size cap for buffered JSON payloads. A chunked body without a
        # declared length has no pre-readable size, so instead of buffering it
        # to count bytes we refuse it here; the streaming ingest endpoints
        # enforce their own caps while reading.
        declared = request.headers.get("content-length")
        if declared and declared.isdigit():
            size = int(declared)
            if size > settings.api_max_body_bytes and not path.startswith(
                _BODY_LIMIT_EXEMPT_PREFIXES
            ):
                return JSONResponse(
                    {"detail": "Request body exceeds the allowed size"},
                    status_code=413,
                )
        elif request.headers.get(
            "transfer-encoding", ""
        ).casefold() == "chunked" and not path.startswith(_BODY_LIMIT_EXEMPT_PREFIXES):
            return JSONResponse(
                {
                    "detail": "Chunked request bodies must declare Content-Length "
                    "or use the streaming ingest endpoints"
                },
                status_code=411,
            )

        # 2. Sliding-window rate limit per principal (or per client IP).
        if settings.api_rate_limit_enabled and path not in RATE_LIMIT_EXEMPT_PATHS:
            if path.startswith("/api/webhooks/"):
                # Signed provider deliveries get their own allowance, so
                # anonymous traffic sharing an address cannot starve them.
                identity, limit = f"webhook:{path}", settings.api_rate_limit_per_minute
            else:
                identity = self._identity(request)
                limit = (
                    settings.api_rate_limit_public_per_minute
                    if identity.startswith("ip:")
                    else settings.api_rate_limit_per_minute
                )
            if self._shared is None:
                allowed, retry_after = self._local.check(identity, limit, 60)
            else:
                try:
                    allowed, retry_after = await run_in_threadpool(
                        self._shared.check, identity, limit, 60
                    )
                except shared_state.RedisError:
                    # A Redis outage must not take the API down with it. Each
                    # instance limits on its own until Redis is back.
                    self._warn_redis_down()
                    allowed, retry_after = self._local.check(identity, limit, 60)
            if not allowed:
                return JSONResponse(
                    {"detail": "Rate limit exceeded; slow down and retry"},
                    status_code=429,
                    headers={"Retry-After": str(retry_after)},
                )
        return await call_next(request)

    def _warn_redis_down(self) -> None:
        now = time.monotonic()
        if now - self._warned_at >= 60:
            self._warned_at = now
            logger.warning(
                "Redis rate limiter unavailable; limiting per instance until it recovers"
            )

    @staticmethod
    def _credential(request: Request) -> tuple[str, str]:
        authorization = request.headers.get("authorization", "")
        if authorization:
            return "auth", authorization.removeprefix("Bearer ").removeprefix("bearer ").strip()
        api_key = request.headers.get("x-api-key", "")
        if api_key:
            return "key", api_key.strip()
        cookie = request.cookies.get(settings.session_cookie_name, "")
        if cookie:
            return "cookie", cookie
        return "", ""

    @staticmethod
    def _verified(token: str) -> bool:
        # Imported lazily: the guard sits below the auth package in the stack.
        from app.auth.api_keys import verify_api_key
        from app.auth.app_auth import me_from_token
        from app.auth.mcp_oauth import principal_from_mcp_token

        try:
            return bool(
                me_from_token(token) or verify_api_key(token) or principal_from_mcp_token(token)
            )
        except Exception:  # noqa: BLE001 - an unverifiable credential is anonymous
            return False

    @classmethod
    def _identity(cls, request: Request) -> str:
        """Bucket per verified credential, otherwise per client address.

        Only a credential that verifies earns its own bucket. Keying on the raw
        header let anyone send a fresh made-up bearer token per request and get
        a fresh allowance each time, which removed the limit entirely.
        """
        kind, token = cls._credential(request)
        if token and cls._verified(token):
            digest = hmac.new(
                settings.jwt_secret.encode(), token.encode(), hashlib.sha256
            ).hexdigest()[:32]
            return f"{kind}:{digest}"
        client = request.client.host if request.client else "unknown"
        return f"ip:{quote(client)}"
