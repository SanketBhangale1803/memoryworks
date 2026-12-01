"""Revoking an MCP connection ends it at once, not when the access token expires.

The security audit found that POST /oauth/revoke on a refresh token left the
access token issued with it working for up to an hour. Access tokens now carry
the id of the grant they came from, and revocation ends the whole grant.
"""

from __future__ import annotations

import base64
import hashlib
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from app.auth.app_auth import create_dev_session, logout
from app.auth.mcp_oauth import issue_access_token
from app.core.config import settings
from app.core.database import connect, row
from app.main import app

VERIFIER = "orgmemory-test-verifier-abcdefghijklmnopqrstuvwxyz0123456789"
REDIRECT = "http://localhost/callback"


def _connect_agent(email: str) -> tuple[TestClient, str, dict]:
    session = create_dev_session(email, "MCP User")
    client = TestClient(app)
    client.cookies.set(settings.session_cookie_name, session["token"])
    client_id = client.post(
        "/api/mcp/oauth/clients",
        headers={"Authorization": f"Bearer {session['token']}"},
        json={"name": "Remote agent", "redirect_uris": [REDIRECT], "scopes": ["read"]},
    ).json()["client_id"]
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
    )
    page = client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "scope": "read",
            "state": "s",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    consent = page.text.split('name="consent" value="', 1)[1].split('"', 1)[0]
    approved = client.post(
        "/oauth/authorize",
        data={"consent": consent, "decision": "allow"},
        follow_redirects=False,
    )
    code = approved.headers["location"].split("code=", 1)[1].split("&", 1)[0]
    tokens = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "redirect_uri": REDIRECT,
            "code_verifier": VERIFIER,
        },
    ).json()
    return client, client_id, tokens


def _active(client: TestClient, access_token: str) -> bool:
    headers = {"Authorization": f"Bearer {access_token}"}
    # The MCP server treats a refused introspection the same as inactive.
    response = client.post("/api/oauth/introspect", headers=headers)
    introspected = response.status_code == 200 and response.json()["active"] is True
    reaches_api = client.get("/api/projects", headers=headers).status_code == 200
    assert introspected == reaches_api
    return reaches_api


def test_revoking_the_refresh_token_ends_its_access_token(graph):
    client, client_id, tokens = _connect_agent("revoke-refresh@example.test")
    assert _active(client, tokens["access_token"])

    client.post("/oauth/revoke", data={"token": tokens["refresh_token"], "client_id": client_id})

    assert not _active(client, tokens["access_token"])


def test_revoking_the_access_token_ends_the_refresh_token_too(graph):
    client, client_id, tokens = _connect_agent("revoke-access@example.test")

    client.post("/oauth/revoke", data={"token": tokens["access_token"], "client_id": client_id})

    assert not _active(client, tokens["access_token"])
    refreshed = client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": tokens["refresh_token"],
        },
    )
    assert refreshed.status_code == 400


def test_revocation_covers_tokens_from_earlier_rotations(graph):
    client, client_id, first = _connect_agent("revoke-rotated@example.test")
    second = client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": first["refresh_token"],
        },
    ).json()
    assert _active(client, first["access_token"]) and _active(client, second["access_token"])

    client.post("/oauth/revoke", data={"token": second["refresh_token"], "client_id": client_id})

    assert not _active(client, first["access_token"])
    assert not _active(client, second["access_token"])


def test_other_connections_keep_working(graph):
    client, client_id, revoked = _connect_agent("revoke-one@example.test")
    _, _, kept = _connect_agent("revoke-other@example.test")

    client.post("/oauth/revoke", data={"token": revoked["refresh_token"], "client_id": client_id})

    assert _active(client, kept["access_token"])


def test_a_revoked_client_loses_its_access_tokens(graph):
    client, client_id, tokens = _connect_agent("revoke-client@example.test")
    with connect() as conn:
        conn.execute(
            "UPDATE mcp_oauth_clients SET revoked_at=? WHERE client_id=?",
            (datetime.now(UTC).isoformat(), client_id),
        )

    response = client.get(
        "/api/projects", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )

    assert response.status_code == 401


def test_tokens_minted_before_grants_still_work_until_they_expire(graph):
    session = create_dev_session("legacy-mcp@example.test", "Legacy")
    user = session["user"]
    legacy, _ = issue_access_token(
        client_id="legacy",
        user_id=user["id"],
        workspace_id=user["active_workspace_id"],
        scopes=["read"],
    )
    assert _active(TestClient(app), legacy)


def test_old_session_tombstones_are_pruned(graph):
    stale = (datetime.now(UTC) - timedelta(days=30)).isoformat()
    with connect() as conn:
        conn.execute(
            "INSERT INTO revoked_sessions(token_hash,revoked_at) VALUES (?,?)",
            ("stale-tombstone", stale),
        )
    session = create_dev_session("prune@example.test", "Prune")

    logout(session["token"])

    assert not row("SELECT 1 AS x FROM revoked_sessions WHERE token_hash='stale-tombstone'")
    assert row("SELECT COUNT(*) AS n FROM revoked_sessions")["n"] >= 1
