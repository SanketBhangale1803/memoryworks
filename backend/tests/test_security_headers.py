"""Every backend response carries baseline security headers."""

from __future__ import annotations

from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from app.core.config import settings
from app.core.security_headers import SecurityHeadersMiddleware
from app.main import app


def test_api_response_has_security_headers(monkeypatch):
    monkeypatch.setattr(settings, "environment", "development")
    client = TestClient(app)

    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["content-security-policy"] == "frame-ancestors 'none'"
    assert "strict-transport-security" not in response.headers


def test_hsts_only_in_production(monkeypatch):
    client = TestClient(app)

    monkeypatch.setattr(settings, "environment", "production")
    response = client.get("/api/health")
    assert response.headers["strict-transport-security"] == ("max-age=31536000; includeSubDomains")

    monkeypatch.setattr(settings, "environment", "development")
    response = client.get("/api/health")
    assert "strict-transport-security" not in response.headers


def test_route_headers_are_not_overwritten():
    async def custom(_request):
        return PlainTextResponse(
            "ok",
            headers={
                "X-Frame-Options": "SAMEORIGIN",
                "Content-Security-Policy": "default-src 'none'",
                "Referrer-Policy": "no-referrer",
            },
        )

    inner = Starlette(routes=[Route("/custom", custom)])
    client = TestClient(SecurityHeadersMiddleware(inner))

    response = client.get("/custom")

    assert response.headers["x-frame-options"] == "SAMEORIGIN"
    assert response.headers["content-security-policy"] == "default-src 'none'"
    assert response.headers["referrer-policy"] == "no-referrer"
    # Headers the route did not set are still filled in.
    assert response.headers["x-content-type-options"] == "nosniff"
