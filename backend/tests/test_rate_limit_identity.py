"""Rate-limit buckets belong to verified credentials, not to header strings.

The audit sent 200 requests, each with a fresh made-up bearer token, and none
was limited: the guard keyed buckets on the raw Authorization header, so every
fake token got a new allowance. Anonymous callers also shared one bucket with
signed GitHub webhooks.
"""

from __future__ import annotations

import secrets

import pytest
from fastapi.testclient import TestClient

from app.auth.app_auth import create_dev_session
from app.core.config import settings
from app.main import app


@pytest.fixture
def tight_limits(graph, monkeypatch):
    monkeypatch.setattr(settings, "api_rate_limit_enabled", True)
    monkeypatch.setattr(settings, "api_rate_limit_public_per_minute", 5)
    monkeypatch.setattr(settings, "api_rate_limit_per_minute", 50)
    monkeypatch.setattr(settings, "github_webhook_secret", "limit-test-secret")
    # A fresh app instance per test so the in-memory limiter starts empty.
    api = app
    while not hasattr(api, "middleware_stack"):
        api = api.app
    api.middleware_stack = None
    return TestClient(app)


def _verify(client: TestClient, headers: dict) -> int:
    return client.post(
        "/api/auth/email/verify",
        json={"email": "x@example.test", "code": "000000"},
        headers=headers,
    ).status_code


def test_made_up_bearer_tokens_share_the_anonymous_bucket(tight_limits):
    codes = [
        _verify(tight_limits, {"Authorization": "Bearer " + secrets.token_hex(8)})
        for _ in range(12)
    ]
    assert 429 in codes, codes


def test_a_verified_session_keeps_its_own_allowance(tight_limits):
    for _ in range(6):
        _verify(tight_limits, {})
    assert _verify(tight_limits, {}) == 429
    session = create_dev_session("limits@example.test", "Limits")["token"]
    assert (
        tight_limits.get("/api/auth/me", headers={"Authorization": f"Bearer {session}"}).status_code
        == 200
    )


def test_anonymous_traffic_cannot_starve_signed_webhooks(tight_limits):
    for _ in range(8):
        _verify(tight_limits, {})
    assert _verify(tight_limits, {}) == 429
    response = tight_limits.post(
        "/api/webhooks/github", content=b"{}", headers={"X-GitHub-Event": "ping"}
    )
    assert response.status_code != 429
