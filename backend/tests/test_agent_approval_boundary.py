"""Agents and automation can request and read approvals, never resolve them.

A security audit found that a read-scoped MCP OAuth token could approve its own
connector write (the Slack message was sent) and approve org plans, and that a
workspace API key could resolve a human-approval work step. It also found
read-scoped tokens changing state on fourteen REST routes. These tests pin the
boundary at the authentication middleware so a new route cannot miss it.
"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from app.audit import AuditService
from app.auth.api_keys import create_api_key
from app.auth.app_auth import create_dev_session, create_workspace
from app.auth.mcp_oauth import issue_access_token
from app.auth.middleware import HUMAN_DECISION_PATH, MCP_READ_ONLY_POST_PATHS
from app.core.database import connect
from app.hcag_adapter import HCAGAdapter
from app.ingestion import IngestionService
from app.main import app
from tests.route_inventory import http_routes

DECISION_PATHS = [
    "/api/connector-tool-calls/call_x/resolve",
    "/api/work/work_x/steps/step_x/resolve",
    "/api/org/plans/plan_x/approve",
    "/api/org/plans/plan_x/reject",
    "/api/memory/proposals/prop_x/resolve",
    "/api/ingest/approvals/job_x/resolve",
    "/api/memories/mem_x/approve",
    "/api/memories/mem_x/reject",
    "/api/repository-refresh-requests/req_x/resolve",
    "/api/actions/approve",
    "/api/actions/deny",
]


@pytest.fixture
def workspace(graph):
    owner = create_dev_session("approval-owner@example.test", "Owner")
    ws = create_workspace("Approval Workspace", owner["token"])
    project_id = IngestionService(graph, HCAGAdapter(graph), AuditService()).create_project(
        "Approvals"
    )
    with connect() as conn:
        conn.execute("INSERT INTO workspace_projects VALUES (?,?)", (ws["id"], project_id))
    user_id = owner["user"]["id"]
    read, _ = issue_access_token(
        client_id="agent", user_id=user_id, workspace_id=ws["id"], scopes=["read"]
    )
    write, _ = issue_access_token(
        client_id="agent", user_id=user_id, workspace_id=ws["id"], scopes=["read", "write"]
    )
    key = create_api_key("Automation", ws["id"], user_id)["api_key"]
    return {
        "project_id": project_id,
        "session": owner["token"],
        "read": read,
        "write": write,
        "key": key,
    }


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("path", DECISION_PATHS)
@pytest.mark.parametrize("credential", ["read", "write", "key"])
def test_agents_and_keys_cannot_resolve_an_approval(workspace, path, credential):
    response = TestClient(app).post(
        path, headers=_bearer(workspace[credential]), json={"approved": True}
    )
    assert response.status_code == 403
    assert "person" in response.json()["detail"]


def test_a_person_still_reaches_the_approval_routes(workspace):
    # The boundary must not block the people approvals exist for: a session
    # gets past the middleware to the route itself (404 for an unknown id).
    response = TestClient(app).post(
        "/api/connector-tool-calls/call_missing/resolve",
        headers=_bearer(workspace["session"]),
        json={"approved": True},
    )
    assert response.status_code != 403


def test_every_approval_route_is_behind_the_human_boundary():
    decision = re.compile(r"/(approve|reject|deny)$|/resolve$")
    not_approvals = {
        # Marking a watch finding handled is bookkeeping, not consent to act.
        "/api/org/watches/{watch_id}/findings/{finding_id}/resolve",
    }
    checked = 0
    for path, _ in http_routes(app):
        if not decision.search(path) or path in not_approvals:
            continue
        concrete = re.sub(r"\{[^}]+\}", "x", path)
        assert HUMAN_DECISION_PATH.match(concrete), f"{path} lets agents decide"
        checked += 1
    assert checked >= len(DECISION_PATHS)


def test_a_read_scoped_token_cannot_change_state(workspace):
    client = TestClient(app)
    created = client.post(
        "/api/projects", headers=_bearer(workspace["read"]), json={"name": "Agent project"}
    )
    assert created.status_code == 403
    assert "write scope" in created.json()["detail"]
    outcome = client.post(
        "/api/outcomes/actions",
        headers=_bearer(workspace["read"]),
        json={"context_event_id": "ctx_x", "action_type": "accepted"},
    )
    assert outcome.status_code == 403


def test_a_read_scoped_token_can_still_read_and_brief(workspace):
    client = TestClient(app)
    assert client.get("/api/projects", headers=_bearer(workspace["read"])).status_code == 200
    briefing = client.post(
        "/api/briefings",
        headers=_bearer(workspace["read"]),
        json={"task": "look into payments latency", "project_id": workspace["project_id"]},
    )
    assert briefing.status_code == 200


def test_a_read_scoped_token_can_be_introspected(workspace):
    # The MCP server checks every incoming token through this endpoint; if a
    # read-only token were refused here, read-only MCP connections would fail.
    response = TestClient(app).post("/api/oauth/introspect", headers=_bearer(workspace["read"]))
    assert response.status_code == 200
    assert response.json()["active"] is True


def test_a_write_scoped_token_can_change_state(workspace):
    created = TestClient(app).post(
        "/api/projects", headers=_bearer(workspace["write"]), json={"name": "Agent project"}
    )
    assert created.status_code == 200


def test_read_only_posts_are_real_routes():
    posts = {path for path, methods in http_routes(app) if "POST" in methods}
    assert posts >= MCP_READ_ONLY_POST_PATHS
