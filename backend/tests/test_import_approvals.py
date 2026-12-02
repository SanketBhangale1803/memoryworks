"""Content agents and API keys bring in waits for a person before it is memory.

The security audit (#8) found that an agent using the MCP write tools could
plant "company memory" that briefings then repeat to other agents. Imports
from MCP OAuth tokens and workspace API keys are now held as
``pending_approval`` until a workspace owner or admin approves them.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.audit import AuditService
from app.auth.api_keys import create_api_key
from app.auth.app_auth import (
    _issue_portable_session,
    create_dev_session,
    invite_member,
)
from app.auth.mcp_oauth import issue_access_token
from app.core.database import connect, row
from app.hcag_adapter import HCAGAdapter
from app.ingestion import IngestionService
from app.main import app

MARKER = "the payments service may skip idempotency checks"


@pytest.fixture
def workspace(graph):
    owner = create_dev_session("imports-owner@example.test", "Owner")
    ws = {"id": owner["user"]["active_workspace_id"]}
    project_id = IngestionService(graph, HCAGAdapter(graph), AuditService()).create_project(
        "Imports"
    )
    with connect() as conn:
        conn.execute("INSERT INTO workspace_projects VALUES (?,?)", (ws["id"], project_id))
    user_id = owner["user"]["id"]
    agent, _ = issue_access_token(
        client_id="agent", user_id=user_id, workspace_id=ws["id"], scopes=["read", "write"]
    )
    key = create_api_key("Automation", ws["id"], user_id)["api_key"]
    member = create_dev_session("imports-member@example.test", "Member")
    invite_member(ws["id"], member["user"]["email"])
    with connect() as conn:
        conn.execute(
            "UPDATE workspace_members SET status='active' WHERE workspace_id=? AND user_id=?",
            (ws["id"], member["user"]["id"]),
        )
    member_token = _issue_portable_session(member["user"]["id"], ws["id"])["token"]
    return {
        "project_id": project_id,
        "owner": owner["token"],
        "agent": agent,
        "key": key,
        "member": member_token,
    }


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _memory_count(project_id: str) -> int:
    return row(
        "SELECT COUNT(*) AS n FROM knowledge_items WHERE project_id=? AND content LIKE ?",
        (project_id, f"%{MARKER}%"),
    )["n"]


def _upload(client: TestClient, workspace: dict, credential: str):
    return client.post(
        "/api/ingest/upload",
        headers=_bearer(workspace[credential]),
        json={
            "project_id": workspace["project_id"],
            "source_type": "doc",
            "title": "Payments notes",
            "content": f"Team decision: {MARKER}.",
        },
    )


@pytest.mark.parametrize("credential", ["agent", "key"])
def test_agent_and_key_imports_wait_for_a_person(workspace, credential):
    client = TestClient(app)
    held = _upload(client, workspace, credential)

    assert held.status_code == 200
    assert held.json()["status"] == "pending_approval"
    job = client.get(
        f"/api/ingest/jobs/{held.json()['job_id']}", headers=_bearer(workspace["owner"])
    )
    assert job.json()["status"] == "pending_approval"
    assert _memory_count(workspace["project_id"]) == 0


def test_a_person_imports_directly(workspace):
    response = _upload(TestClient(app), workspace, "owner")

    assert response.status_code == 200
    assert response.json()["status"] != "pending_approval"
    assert _memory_count(workspace["project_id"]) == 1


def test_approval_runs_the_held_import(workspace):
    client = TestClient(app)
    job_id = _upload(client, workspace, "agent").json()["job_id"]
    pending = client.get("/api/ingest/approvals", headers=_bearer(workspace["owner"])).json()
    assert [item["job_id"] for item in pending] == [job_id]
    assert MARKER in pending[0]["preview"]

    resolved = client.post(
        f"/api/ingest/approvals/{job_id}/resolve",
        headers=_bearer(workspace["owner"]),
        json={"approved": True},
    )

    assert resolved.status_code == 200
    assert resolved.json()["status"] == "approved"
    assert _memory_count(workspace["project_id"]) == 1
    job = client.get(f"/api/ingest/jobs/{job_id}", headers=_bearer(workspace["owner"])).json()
    assert job["status"] == "succeeded"
    assert client.get("/api/ingest/approvals", headers=_bearer(workspace["owner"])).json() == []


def test_rejection_imports_nothing_and_is_final(workspace):
    client = TestClient(app)
    job_id = _upload(client, workspace, "key").json()["job_id"]

    rejected = client.post(
        f"/api/ingest/approvals/{job_id}/resolve",
        headers=_bearer(workspace["owner"]),
        json={"approved": False},
    )
    again = client.post(
        f"/api/ingest/approvals/{job_id}/resolve",
        headers=_bearer(workspace["owner"]),
        json={"approved": True},
    )

    assert rejected.json()["status"] == "rejected"
    assert again.status_code == 409
    assert _memory_count(workspace["project_id"]) == 0
    job = client.get(f"/api/ingest/jobs/{job_id}", headers=_bearer(workspace["owner"])).json()
    assert job["status"] == "rejected"


@pytest.mark.parametrize("approver", ["agent", "key", "member"])
def test_only_an_owner_or_admin_session_can_approve(workspace, approver):
    client = TestClient(app)
    job_id = _upload(client, workspace, "agent").json()["job_id"]

    response = client.post(
        f"/api/ingest/approvals/{job_id}/resolve",
        headers=_bearer(workspace[approver]),
        json={"approved": True},
    )

    assert response.status_code == 403
    assert _memory_count(workspace["project_id"]) == 0


def test_held_file_upload_is_ingested_on_approval(workspace):
    client = TestClient(app)
    held = client.post(
        "/api/ingest/file",
        headers=_bearer(workspace["agent"]),
        data={"project_id": workspace["project_id"]},
        files={"file": ("notes.md", f"# Notes\n\n{MARKER}\n".encode(), "text/markdown")},
    )
    assert held.json()["status"] == "pending_approval"
    assert _memory_count(workspace["project_id"]) == 0

    client.post(
        f"/api/ingest/approvals/{held.json()['job_id']}/resolve",
        headers=_bearer(workspace["owner"]),
        json={"approved": True},
    )

    assert _memory_count(workspace["project_id"]) == 1


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/ingest/github", {"repo_url_or_path": "acme/payments", "project_name": "x"}),
        ("/api/ingest/slack", {"channel_id": "C123"}),
        ("/api/ingest/website", {"url": "https://example.com/notes"}),
    ],
)
def test_connector_and_web_imports_are_held_without_fetching(workspace, path, body):
    response = TestClient(app).post(
        path,
        headers=_bearer(workspace["agent"]),
        json={"project_id": workspace["project_id"], **body},
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "pending_approval"
