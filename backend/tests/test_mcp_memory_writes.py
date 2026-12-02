"""Authorization at the HTTP boundary behind the memory-changing MCP tools."""

import json

import pytest
from fastapi.testclient import TestClient

from app.api import routes
from app.auth.app_auth import create_dev_session, create_workspace, issue_session
from app.auth.mcp_oauth import issue_access_token
from app.core.config import settings
from app.core.database import connect, new_id, rows, utcnow
from app.governance.scopes import ScopeService
from app.main import app


def _setup(graph):
    owner = create_dev_session("mcp-writes@example.com", "MCP Owner")
    workspace = create_workspace("MCP writes", owner["token"])["id"]
    user_id = owner["user"]["id"]
    session = issue_session(user_id, workspace)["token"]
    project = routes.ingestion.create_project(
        "API", "https://github.com/acme/api", workspace_id=workspace
    )
    return workspace, user_id, project, session


def _oauth(workspace, user_id, scopes):
    token, _ = issue_access_token(
        client_id="fixture", user_id=user_id, workspace_id=workspace, scopes=scopes
    )
    return {"Authorization": f"Bearer {token}"}


def _work(workspace, project, context=None):
    work, step, now = new_id("work"), new_id("step"), utcnow()
    with connect() as conn:
        conn.execute(
            """INSERT INTO memory_work
            (id,workspace_id,project_id,objective,status,requested_by,target_connector,context_envelope_id,artifact_id,confidence,context_json,created_at,updated_at)
            VALUES (?,?,?,'Release API','awaiting_approval','Owner','github','','',0,?,?,?)""",
            (work, workspace, project, json.dumps(context or {}), now, now),
        )
        conn.execute(
            """INSERT INTO memory_work_steps
            (id,work_id,position,step_type,title,description,status,approval_required,risk_level,connector,input_json,output_json,resolved_by,created_at,updated_at)
            VALUES (?,?,1,'connector_action','Release','Release','pending_approval',1,'high','github','{}','{}','',?,?)""",
            (step, work, now, now),
        )
    return work, step


def _client(peer="203.0.113.9"):
    async def client_app(scope, receive, send):
        await app({**scope, "client": (peer, 12345)}, receive, send)

    return TestClient(client_app)


@pytest.mark.parametrize("kind", ["github", "slack", "upload", "compile", "create", "complete"])
def test_memory_routes_reject_read_only_oauth(graph, monkeypatch, kind):
    workspace, user_id, project, _ = _setup(graph)
    work, step = _work(workspace, project)
    monkeypatch.setattr(settings, "background_work_enabled", False)
    requests = {
        "github": (
            "/api/ingest/github",
            {
                "repo_url_or_path": "https://github.com/acme/new",
                "project_name": "New",
                "background": True,
            },
        ),
        "slack": (
            "/api/ingest/slack",
            {"project_id": project, "channel_id": "C_API", "background": True},
        ),
        "upload": (
            "/api/ingest/upload",
            {
                "project_id": project,
                "source_type": "doc",
                "title": "API",
                "content": "API policy",
                "background": True,
            },
        ),
        "compile": (
            "/api/memory/skills/compile",
            {"project_id": project, "name": "Release"},
        ),
        "create": (
            "/api/work",
            {"project_id": project, "objective": "Prepare a release"},
        ),
        "complete": (
            f"/api/work/{work}/steps/{step}/complete",
            {"output": {"done": True}},
        ),
    }
    path, body = requests[kind]
    response = _client().post(path, json=body, headers=_oauth(workspace, user_id, ["read"]))
    assert response.status_code == 403
    assert rows("SELECT * FROM ingestion_jobs") == []
    assert rows("SELECT * FROM background_jobs") == []


@pytest.mark.parametrize(
    "case",
    ["remote", "oauth_loopback", "production", "hosted_loopback", "forwarded_loopback"],
)
def test_github_http_rejects_server_paths_before_enqueue(graph, monkeypatch, tmp_path, case):
    workspace, user_id, _, session = _setup(graph)
    monkeypatch.setattr(settings, "background_work_enabled", False)
    source = tmp_path / "private-repository"
    source.mkdir()
    headers = {"Authorization": f"Bearer {session}"}
    peer = "203.0.113.9" if case == "remote" else "127.0.0.1"
    if case == "oauth_loopback":
        headers = _oauth(workspace, user_id, ["read", "write"])
    if case == "production":
        monkeypatch.setattr(settings, "environment", "production")
    if case == "hosted_loopback":
        monkeypatch.setattr(settings, "public_base_url", "https://memory.test")
    if case == "forwarded_loopback":
        headers["X-Forwarded-For"] = "203.0.113.9"
    response = _client(peer).post(
        "/api/ingest/github",
        json={
            "repo_url_or_path": str(source),
            "project_name": "Private",
            "background": True,
        },
        headers=headers,
    )
    assert response.status_code == 403
    assert rows("SELECT * FROM ingestion_jobs") == []
    assert rows("SELECT * FROM background_jobs") == []


def _approve(client, job_id, session):
    # Agent imports wait for a person (audit #8); the owner approves here.
    response = client.post(
        f"/api/ingest/approvals/{job_id}/resolve",
        json={"approved": True},
        headers={"Authorization": f"Bearer {session}"},
    )
    assert response.status_code == 200, response.text


def test_github_slug_is_converted_to_a_remote_url_before_enqueue(graph, monkeypatch):
    workspace, user_id, _, session = _setup(graph)
    monkeypatch.setattr(settings, "background_work_enabled", False)
    client = _client()
    response = client.post(
        "/api/ingest/github",
        json={
            "repo_url_or_path": "acme/new",
            "project_name": "New",
            "background": True,
        },
        headers=_oauth(workspace, user_id, ["read", "write"]),
    )
    assert response.status_code == 200
    assert response.json()["status"] == "pending_approval"
    assert rows("SELECT * FROM background_jobs") == []
    _approve(client, response.json()["job_id"], session)
    jobs = rows("SELECT * FROM background_jobs")
    assert len(jobs) == 1
    assert (
        json.loads(jobs[0]["payload_json"])["request"]["repo_url_or_path"]
        == "https://github.com/acme/new"
    )


@pytest.mark.parametrize("case", ["viewer", "team"])
def test_github_reimport_requires_workspace_and_project_write_access(graph, monkeypatch, case):
    workspace, user_id, project, session = _setup(graph)
    monkeypatch.setattr(settings, "background_work_enabled", False)
    with connect() as conn:
        conn.execute(
            "UPDATE workspace_members SET role=? WHERE workspace_id=? AND user_id=?",
            ("viewer" if case == "viewer" else "member", workspace, user_id),
        )
    if case == "team":
        scopes = ScopeService()
        team = scopes.create_team(workspace, "Private")
        scopes.assign_project(project, team["id"], "write")
    response = _client().post(
        "/api/ingest/github",
        json={
            "repo_url_or_path": "https://github.com/acme/api",
            "project_name": "Renamed",
            "background": True,
        },
        headers={"Authorization": f"Bearer {session}"},
    )
    assert response.status_code == 403
    assert rows("SELECT * FROM ingestion_jobs") == []


def test_skill_compile_rejects_another_workspaces_team_even_for_owner(graph, monkeypatch):
    workspace, user_id, project, _ = _setup(graph)
    other = create_workspace("Other", issue_session(user_id, workspace)["token"])["id"]
    team = ScopeService().create_team(other, "Foreign")

    def no_compile(*args, **kwargs):
        pytest.fail("foreign team reached skill compiler")

    monkeypatch.setattr(routes.company_brain, "compile_skill", no_compile)
    response = _client().post(
        "/api/memory/skills/compile",
        json={"project_id": project, "name": "API", "team_id": team["id"]},
        headers=_oauth(workspace, user_id, ["read", "write"]),
    )
    assert response.status_code == 403


def test_work_completion_is_workspace_bound_even_for_a_shared_project(graph):
    workspace, user_id, project, session = _setup(graph)
    other = create_workspace("Other work", session)["id"]
    with connect() as conn:
        conn.execute("INSERT INTO workspace_projects VALUES (?,?)", (other, project))
    work, step = _work(other, project)
    response = _client().post(
        f"/api/work/{work}/steps/{step}/complete",
        json={"output": {"done": True}},
        headers=_oauth(workspace, user_id, ["read", "write"]),
    )
    assert response.status_code == 403


def test_completing_a_work_step_cannot_approve_it(graph):
    workspace, user_id, project, _ = _setup(graph)
    work, step = _work(workspace, project)
    response = _client().post(
        f"/api/work/{work}/steps/{step}/complete",
        json={"output": {"approved": True, "status": "approved"}},
        headers=_oauth(workspace, user_id, ["read", "write"]),
    )
    assert response.status_code == 400
    assert "approved before completion" in response.json()["detail"]
    assert rows("SELECT status FROM memory_work_steps WHERE id=?", (step,)) == [
        {"status": "pending_approval"}
    ]


@pytest.mark.parametrize("target_team", [True, False])
def test_skill_compilation_preserves_the_destination_teams_visibility(graph, target_team):
    workspace, user_id, project, _ = _setup(graph)
    scopes = ScopeService()
    team_a = scopes.create_team(workspace, "A")["id"]
    team_b = scopes.create_team(workspace, "B")["id"]
    for source, team in [("public", None), ("private-a", team_a), ("private-b", team_b)]:
        if team:
            scopes.bind_source(project, source, [team])
        routes.company_memory.create(
            project, "policy", source, f"Policy for {source}", [source], 0.95, {}
        )
    response = _client().post(
        "/api/memory/skills/compile",
        json={"project_id": project, "name": "Release", "team_id": team_a if target_team else ""},
        headers=_oauth(workspace, user_id, ["read", "write"]),
    )
    assert response.status_code == 200
    sources = set(response.json()["spec"]["evidence"])
    assert sources == ({"public", "private-a"} if target_team else {"public"})


def test_work_completion_cannot_read_another_teams_saved_context(graph):
    workspace, user_id, project, _ = _setup(graph)
    scopes = ScopeService()
    team = scopes.create_team(workspace, "Private")
    scopes.bind_source(project, "private-source", [team["id"]])
    memory = routes.company_memory.create(
        project, "policy", "Private policy", "Secret procedure", ["private-source"], 0.95, {}
    )
    work, step = _work(workspace, project, {"memory_units": [memory]})
    with connect() as conn:
        conn.execute(
            "UPDATE workspace_members SET role='member' WHERE workspace_id=? AND user_id=?",
            (workspace, user_id),
        )
    response = _client().post(
        f"/api/work/{work}/steps/{step}/complete",
        json={"output": {"done": True}},
        headers=_oauth(workspace, user_id, ["read", "write"]),
    )
    assert response.status_code == 403


def test_remote_repository_never_uses_a_mounted_local_directory(graph, monkeypatch, tmp_path):
    from app.ingestion.repository import RepositoryIngestor

    mount = tmp_path / "mount"
    (mount / "private").mkdir(parents=True)
    monkeypatch.setattr(settings, "local_repo_mount", mount)
    monkeypatch.setattr(settings, "repo_cache_dir", tmp_path / "cache")
    seen = []
    connector = type(
        "GitHubStub", (), {"clone": lambda self, source, target: seen.append((source, target))}
    )()
    ingestor = RepositoryIngestor(routes.ingestion, graph, connector)
    source = "https://github.com/startup/private"
    root, temporary = ingestor._checkout(source, "prj_fixture")
    assert temporary is True
    assert root == tmp_path / "cache" / "prj_fixture"
    assert seen == [(source, root)]


@pytest.mark.parametrize("kind", ["upload", "slack"])
def test_background_imports_keep_validated_scope_and_record_the_result(graph, monkeypatch, kind):
    from app import jobs

    workspace, user_id, project, session = _setup(graph)
    monkeypatch.setattr(settings, "background_work_enabled", False)
    team = ScopeService().create_team(workspace, "API team")["id"]
    body = {"project_id": project, "background": True, "team_ids": [team]}
    seen = []
    if kind == "upload":
        body.update(source_type="doc", title="Policy", content="Release carefully")

        def ingest_item(*args):
            seen.append(args[-1]["team_ids"])
            return {"knowledge_items_created": 1}

        monkeypatch.setattr(routes.ingestion, "ingest_item", ingest_item)
    else:
        body.update(channel_id="C_API")

        class SlackStub:
            def __init__(self, *args):
                pass

            def ingest_channel(self, pid, channel, limit, team_ids):
                assert (pid, channel, limit) == (project, "C_API", 200)
                seen.append(team_ids)
                return {"project_id": project, "knowledge_items_created": 1}

        monkeypatch.setattr(routes, "SlackIngestor", SlackStub)
        monkeypatch.setattr(routes.connector_sync, "enqueue", lambda *args, **kwargs: {})
    headers = _oauth(workspace, user_id, ["read", "write"])
    client = _client()
    response = client.post(f"/api/ingest/{kind}", json=body, headers=headers)
    assert response.status_code == 200
    assert response.json()["status"] == "pending_approval"
    assert rows("SELECT * FROM background_jobs") == []
    _approve(client, response.json()["job_id"], session)
    assert seen == []
    queued = rows("SELECT * FROM background_jobs")
    assert len(queued) == 1
    assert jobs.run_job(queued[0]["id"]) is True
    assert seen == [[team]]
    result = client.get(f"/api/ingest/jobs/{response.json()['job_id']}", headers=headers)
    assert result.status_code == 200
    assert result.json()["status"] == "succeeded"
    assert result.json()["result"]["knowledge_items_created"] == 1
