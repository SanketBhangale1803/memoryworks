from __future__ import annotations

import re

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.auth.api_keys import verify_api_key
from app.auth.app_auth import bearer_token, me_from_token
from app.auth.mcp_oauth import principal_from_mcp_token
from app.core.config import settings

PUBLIC_API_PATHS = {
    "/api/health",
    "/api/health/graph",
    "/api/auth/providers",
    "/api/auth/demo-login",
    "/api/models",
    "/api/platforms",
    "/api/auth/dev-login",
    "/api/auth/email/request",
    "/api/auth/email/verify",
    "/api/auth/github/start",
    "/api/auth/github/callback",
    "/api/auth/google/start",
    "/api/auth/google/callback",
    "/api/connectors/github/auth/callback",
    "/api/connectors/slack/auth/callback",
    "/api/auth/slack/callback",
    "/api/webhooks/github",
}

PUBLIC_DEMO_BLOCKED_MUTATION_PREFIXES = (
    "/api/connectors",
    "/api/execute",
    "/api/importers",
    "/api/ingest",
    "/api/keys",
    "/api/mcp/oauth/clients",
)


# POSTs that only read. A read-scoped MCP OAuth token may call these and every
# GET; any other state-changing request needs the write scope. Default-deny, so
# a new mutating route is protected without remembering to check scopes.
MCP_READ_ONLY_POST_PATHS = {
    "/api/ask",
    "/api/ask/stream",
    "/api/briefings",
    "/api/org/ask",
    "/api/org/ask/stream",
    "/api/org/followups",
    "/api/simulate",
    "/api/correlate",
    # The MCP server validates every incoming token here, read-only ones too.
    "/api/oauth/introspect",
}

# Approvals are a person's decision. Agents (MCP OAuth tokens) and automation
# (workspace API keys) may request and read them, never resolve them.
HUMAN_DECISION_PATH = re.compile(
    r"^/api/(?:"
    r"connector-tool-calls/[^/]+/resolve"
    r"|work/[^/]+/steps/[^/]+/resolve"
    r"|org/plans/[^/]+/(?:approve|reject)"
    r"|memory/proposals/[^/]+/resolve"
    r"|ingest/approvals/[^/]+/resolve"
    r"|memories/[^/]+/(?:approve|reject)"
    r"|repository-refresh-requests/[^/]+/resolve"
    r"|actions/(?:approve|deny)"
    r")$"
)

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


class AuthenticationBoundaryMiddleware(BaseHTTPMiddleware):
    """Make authentication the default boundary for every application API."""

    async def dispatch(self, request: Request, call_next):
        path = request.url.path.rstrip("/") or "/"
        if (
            not path.startswith("/api")
            or path in PUBLIC_API_PATHS
            or path.startswith("/api/webhooks/")
            or request.method == "OPTIONS"
        ):
            return await call_next(request)

        authorization = request.headers.get("authorization", "")
        if not authorization:
            cookie_token = request.cookies.get(settings.session_cookie_name, "")
            if cookie_token:
                headers = list(request.scope["headers"])
                headers.append((b"authorization", f"Bearer {cookie_token}".encode()))
                request.scope["headers"] = headers
                authorization = f"Bearer {cookie_token}"

        token = bearer_token(authorization)
        if not token:
            return JSONResponse({"detail": "Authentication required"}, status_code=401)
        kind = ""
        oauth = None
        if me_from_token(token):
            kind = "session"
        elif verify_api_key(token):
            kind = "api_key"
        else:
            oauth = principal_from_mcp_token(token)
            if oauth:
                kind = "mcp_oauth"
        if not kind:
            return JSONResponse({"detail": "Authentication required"}, status_code=401)
        if kind != "session" and HUMAN_DECISION_PATH.match(path):
            return JSONResponse(
                {
                    "detail": (
                        "Approvals are made by a person in the MemoryWorks app; "
                        "agent tokens and API keys cannot resolve them"
                    )
                },
                status_code=403,
            )
        if (
            oauth
            and request.method not in SAFE_METHODS
            and path not in MCP_READ_ONLY_POST_PATHS
            and "write" not in (oauth.get("oauth_scopes") or [])
        ):
            return JSONResponse(
                {"detail": "MCP OAuth token does not include the write scope"},
                status_code=403,
            )
        if (
            settings.public_demo_mode
            and request.method not in {"GET", "HEAD", "OPTIONS"}
            and path.startswith(PUBLIC_DEMO_BLOCKED_MUTATION_PREFIXES)
        ):
            return JSONResponse(
                {
                    "detail": (
                        "This external integration or execution path is disabled "
                        "in the public demo"
                    )
                },
                status_code=403,
            )
        return await call_next(request)
