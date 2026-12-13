"""Hermetic authorization regression audit. Failures are security findings, not expected failures.

Run from backend: python -m pytest tests/security -q -p no:cacheprovider -n 4
Evidence (synthetic fixture data; credentials redacted) is written per case beneath
``data/harness-runs/worker1-authz-audit/evidence``. Every registered route in the
three audited modules is derived from the actual ASGI application, not a route list.
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import re
import socket
import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, get_args, get_origin

import httpx
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.api import org_routes, routes
from app.auth.api_keys import create_api_key, revoke_api_key
from app.auth.app_auth import (
    _hash_token,
    _issue_portable_session,
    create_dev_session,
    create_workspace,
    invite_member,
    issue_session,
)
from app.auth.mcp_oauth import issue_access_token, register_mcp_client
from app.auth.middleware import PUBLIC_API_PATHS
from app.auth.vault import OAuthTokenVault
from app.core.config import settings
from app.core.database import PostgresConnection, connect, new_id, row, utcnow
from app.governance.scopes import ScopeService
from app.main import app
from app.outcomes import record_context
from app.outcomes.ledger import record_action, record_outcome
from tests.route_inventory import all_routes

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = ROOT / "data/harness-runs/worker1-authz-audit/evidence"
MODULES = {"app.api.routes", "app.api.org_routes", "app.auth.mcp_oauth"}
# FastAPI 0.13x+ keeps included routers' routes off app.routes; the shared
# inventory flattens them so no route is silently skipped.
API_ROUTES = tuple(r for r in all_routes(app) if isinstance(r, APIRoute))
ROUTES = tuple(r for r in API_ROUTES if r.endpoint.__module__ in MODULES)
CASES = (
    "none",
    "b_session",
    "b_key",
    "a_member",
    "a_key",
    "read_oauth",
    "expired",
    "revoked_session",
    "revoked_key",
    "revoked_portable_session",
)
READ_POSTS = {
    "ask",
    "ask_stream",
    "create_briefing",
    "simulate",
    "correlate",
    "ask_org",
    "ask_org_stream",
    "org_followups",
    "introspect_mcp_token",
}
AUTH_FLOWS = {
    r.name
    for r in ROUTES
    if "/auth/" in r.path or r.path.startswith("/oauth") or r.path.startswith("/.well-known")
}
SNAPSHOT_TABLES = (
    "projects",
    "workspace_projects",
    "workspace_members",
    "teams",
    "team_members",
    "project_teams",
    "knowledge_items",
    "memory_units",
    "source_revisions",
    "memory_change_sets",
    "source_scopes",
    "memory_scopes",
    "operational_memories",
    "beliefs",
    "runbooks",
    "actions",
    "context_events",
    "action_events",
    "outcome_events",
    "memory_work",
    "memory_work_steps",
    "skill_specs",
    "artifacts",
    "artifact_revisions",
    "api_keys",
    "ingestion_jobs",
    "connector_tool_calls",
    "connector_sync_jobs",
    "repository_refresh_requests",
    "memory_proposals",
    "import_approvals",
    "org_tasks",
    "org_watches",
    "org_watch_findings",
    "org_action_plans",
    "operational_assertions",
    "learned_skills",
    "execution_runs",
    "custom_connectors",
    "mcp_oauth_clients",
)


def _insert(table: str, **values: Any) -> str:
    """Seed real records using their current required-column contract."""
    now = utcnow()
    with connect() as conn:
        if isinstance(conn, PostgresConnection):
            columns_info = conn.execute(
                """SELECT attname, format_type(atttypid, atttypmod) AS kind
                   FROM pg_attribute WHERE attrelid = ?::regclass AND attnum > 0
                   AND NOT attisdropped AND attnotnull AND NOT atthasdef AND attidentity = ''""",
                (table,),
            )
            required_columns = [(col[0], col[1]) for col in columns_info]
        else:
            required_columns = [
                (col[1], col[2])
                for col in conn.execute(f"PRAGMA table_info({table})")
                if col[3] and col[4] is None
            ]
        for name, typ in required_columns:
            if name in values:
                continue
            if name.endswith("_at") or name in {"last_verified", "valid_from", "requested_at"}:
                values[name] = now
            elif "json" in name:
                values[name] = (
                    "[]"
                    if any(
                        t in name
                        for t in (
                            "ids",
                            "steps",
                            "evidence",
                            "added",
                            "updated",
                            "invalidated",
                            "conflicts",
                            "operations",
                            "results",
                        )
                    )
                    else "{}"
                )
            elif typ in {"INTEGER", "REAL", "bigint", "double precision"}:
                values[name] = 0
            else:
                values[name] = "audit-fixture"
        columns = ",".join(values)
        conn.execute(
            f"INSERT INTO {table} ({columns}) VALUES ({','.join('?' for _ in values)})",
            tuple(values.values()),
        )
    return str(values.get("id", ""))


def _tenant(label: str, graph) -> dict:
    secret = f"AUTHZ_PRIVATE_{label}_CONTENT"
    owner = create_dev_session(f"owner-{label.lower()}@audit.invalid", f"Owner {label}")
    ws = create_workspace(f"AUTHZ_PRIVATE_{label}_WORKSPACE", owner["token"])["id"]
    uid = owner["user"]["id"]
    session = issue_session(uid, ws)["token"]
    key = create_api_key(f"AUTHZ_PRIVATE_{label}_KEY", ws, uid)
    scopes = ScopeService()
    team = scopes.create_team(ws, f"AUTHZ_PRIVATE_{label}_TEAM")["id"]
    open_team = scopes.create_team(ws, f"Public team {label}")["id"]
    project = routes.ingestion.create_project(
        f"AUTHZ_PRIVATE_{label}_PROJECT",
        f"https://github.com/audit-{label.lower()}/private",
        workspace_id=ws,
        team_ids=[team],
    )
    open_project = routes.ingestion.create_project(
        f"Shared project {label}",
        f"https://github.com/audit-{label.lower()}/shared",
        workspace_id=ws,
    )
    result = {
        "workspace_id": ws,
        "user_id": uid,
        "session": session,
        "api_key": key["api_key"],
        "key_id": key["id"],
        "project_id": project,
        "open_project": open_project,
        "team_id": team,
        "open_team": open_team,
        "secret": secret,
    }
    for suffix, pid in (("", project), ("open_", open_project)):
        source = f"authz-source-{label.lower()}-{suffix or 'private'}"
        scopes.bind_source(pid, source, [team])
        _insert(
            "knowledge_items",
            id=f"item-{label}-{suffix}",
            project_id=pid,
            source_type="report",
            source_id=source,
            source_title=secret,
            source_url="https://fixture.invalid/source",
            content=secret,
            metadata_json=json.dumps({"team_ids": [team]}),
        )
        memory = routes.company_memory.create(
            pid, "policy", secret + suffix, secret, [source], 0.95, {}
        )
        revision, _ = routes.company_brain.record_source_revision(
            pid, source, "report", secret, secret, {}
        )
        result[suffix + "source_id"] = source
        result[suffix + "memory_id"] = memory["id"]
        result[suffix + "revision_id"] = revision["id"]
        result[suffix + "change_id"] = _insert(
            "memory_change_sets",
            id=new_id("change"),
            project_id=pid,
            source_id=source,
            source_revision_id=revision["id"],
            added_json=json.dumps([memory["id"]]),
        )
        context = record_context(
            project_id=pid,
            workspace_id=ws,
            principal_id=uid,
            query=secret,
            result={
                "answer": secret,
                "answer_scope": "briefing",
                "evidence": [{"source_id": source}],
            },
            surface="github_check",
        )
        assert context
        action = record_action(context_event_id=context, workspace_id=ws, action_type="used")
        record_outcome(
            context_event_id=context,
            workspace_id=ws,
            outcome="succeeded",
            action_event_id=action["id"],
        )
        result[suffix + "context_event_id"] = context
        result[suffix + "action_event_id"] = action["id"]
        work = _insert(
            "memory_work",
            id=new_id("work"),
            workspace_id=ws,
            project_id=pid,
            objective=secret,
            status="awaiting_approval",
            requested_by=uid,
            context_json=json.dumps({"memory_units": [memory], "answer": secret}),
        )
        step = _insert(
            "memory_work_steps",
            id=new_id("step"),
            work_id=work,
            position=1,
            step_type="connector_action",
            title=secret,
            description=secret,
            status="pending_approval",
            approval_required=1,
            connector="email",
        )
        result[suffix + "work_id"], result[suffix + "step_id"] = work, step
        result[suffix + "skill_spec_id"] = _insert(
            "skill_specs",
            id=new_id("spec"),
            project_id=pid,
            name=secret,
            version=1,
            team_id=team,
            spec_json=json.dumps({"steps": [secret], "evidence": [source]}),
        )
        result[suffix + "job_id"] = _insert(
            "ingestion_jobs",
            id=new_id("job"),
            workspace_id=ws,
            project_id=pid,
            source="upload",
            source_ref=secret,
            status="succeeded",
            result_json=json.dumps({"project_id": pid, "content": secret}),
        )
    # A held agent import on the main job: its preview is the workspace's secret.
    _insert(
        "import_approvals",
        job_id=result["job_id"],
        workspace_id=ws,
        project_id=project,
        source="upload",
        source_ref=secret,
        job_kind="source.ingest",
        payload_json=json.dumps({"source": "upload", "request": {}, "job_id": result["job_id"]}),
        preview=secret,
        requested_by=uid,
        auth_type="mcp_oauth",
        status="pending",
    )
    result["runbook_id"] = _insert(
        "runbooks",
        id=new_id("rb"),
        project_id=project,
        runbook_key=label,
        name=secret,
        description=secret,
        risk_level="low",
        confidence=0.9,
        yaml_path="",
        json_path="",
        payload_json=json.dumps(
            {
                "name": secret,
                "steps": [
                    {
                        "id": "step-fixture",
                        "action_type": "read_only",
                        "title": secret,
                        "command_template": "true",
                    }
                ],
            }
        ),
    )
    result["action_id"] = _insert(
        "actions",
        id=new_id("act"),
        project_id=project,
        runbook_id=result["runbook_id"],
        step_id="step-fixture",
        action_type="read_only",
        summary=secret,
        command_preview="true",
        params_json="{}",
        decision="require_approval",
        status="pending",
        reason=secret,
        risk_score=10,
    )
    result["legacy_memory_id"] = _insert(
        "operational_memories",
        id=new_id("omem"),
        project_id=project,
        statement=secret,
        memory_type="policy",
        confidence=0.9,
        status="proposed",
    )
    result["assertion_id"] = _insert(
        "operational_assertions",
        id=new_id("assert"),
        project_id=project,
        title=secret,
        claim=secret,
        status="proposed",
    )
    result["impact_id"] = _insert(
        "change_impacts",
        id=new_id("impact"),
        project_id=project,
        summary=secret,
        status="ready",
        severity="low",
        payload_json=json.dumps({"summary": secret}),
    )
    result["event_id"] = _insert(
        "semantic_change_events",
        id=new_id("evt"),
        project_id=project,
        delivery_id=f"delivery-{label}",
        event_type="github_push",
        repository=f"audit-{label.lower()}/private",
        status="ready",
        result_json=json.dumps({"summary": secret}),
    )
    result["envelope_id"] = _insert(
        "context_envelopes",
        id=new_id("env"),
        project_id=project,
        principal_id=uid,
        query=secret,
        task_type="audit",
        expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        compiled_context_json=json.dumps({"text": secret}),
    )
    result["activation_id"] = _insert(
        "context_activation_runs",
        id=new_id("activate"),
        project_id=project,
        principal_id=uid,
        query=secret,
        status="completed",
        token_budget=6000,
        compiled_context_json=json.dumps({"text": secret}),
    )
    result["execution_id"] = _insert(
        "execution_runs",
        id=new_id("exec"),
        workspace_id=ws,
        project_id=project,
        executor="claude",
        status="succeeded",
        task=secret,
        prompt=secret,
    )
    result["skill_id"] = _insert(
        "learned_skills",
        id=new_id("skill"),
        workspace_id=ws,
        project_id=project,
        name=secret,
        trigger=secret,
        status="active",
    )
    result["sync_id"] = _insert(
        "connector_sync_jobs",
        id=new_id("sync"),
        workspace_id=ws,
        user_id=uid,
        provider="github",
        resource_id=f"audit-{label.lower()}/private",
        project_id=project,
        cursor_json="{}",
        status="succeeded",
        idempotency_key=label,
        next_attempt_at=utcnow(),
    )
    result["call_id"] = _insert(
        "connector_tool_calls",
        id=new_id("call"),
        workspace_id=ws,
        user_id=uid,
        provider="slack",
        tool_name="send_message",
        tool_kind="write",
        risk_level="medium",
        arguments_encrypted="fixture-invalid-ciphertext",
        argument_summary_json=json.dumps({"text": secret}),
        idempotency_key=label,
        status="pending_approval",
    )
    result["request_id"] = _insert(
        "repository_refresh_requests",
        id=new_id("refresh"),
        workspace_id=ws,
        user_id=uid,
        project_id=project,
        repository=f"audit-{label.lower()}/private",
        reason=secret,
        status="pending_approval",
    )
    result["proposal_id"] = _insert(
        "memory_proposals",
        id=new_id("prop"),
        workspace_id=ws,
        user_id=uid,
        project_id=project,
        kind="fact",
        subject=secret,
        content=secret,
        reason=secret,
        origin="webmcp",
        idempotency_key=label,
        status="pending_approval",
    )
    result["task_id"] = _insert(
        "org_tasks",
        id=new_id("task"),
        workspace_id=ws,
        project_id=project,
        title=secret,
        description=secret,
    )
    result["plan_id"] = _insert(
        "org_action_plans",
        id=new_id("plan"),
        workspace_id=ws,
        project_id=project,
        created_by=uid,
        summary=secret,
    )
    result["watch_id"] = _insert(
        "org_watches",
        id=new_id("watch"),
        workspace_id=ws,
        name=secret,
        created_by=uid,
        space_ids_json=json.dumps([project]),
        checks_json='["stale"]',
    )
    result["finding_id"] = _insert(
        "org_watch_findings",
        id=new_id("finding"),
        workspace_id=ws,
        watch_id=result["watch_id"],
        kind="stale",
        headline=secret,
        fingerprint=label,
        status="open",
    )
    result["open_task_id"] = _insert(
        "org_tasks",
        id=new_id("task"),
        workspace_id=ws,
        project_id=open_project,
        title=secret,
        description=secret,
        source_memory_ids_json=json.dumps([result["open_memory_id"]]),
    )
    routes.company_memory.create(
        open_project,
        "decision",
        secret + " decision",
        secret + " release is blocked pending approval",
        [result["open_source_id"]],
        0.95,
        {},
    )
    routes.company_memory.create(
        open_project,
        "ownership",
        "audit-service",
        secret + " owns audit-service",
        [result["open_source_id"]],
        0.95,
        {},
    )
    result["answer_id"] = new_id("answer")
    from app.core import streams

    streams.open_stream(result["answer_id"], uid)
    result["agent_id"] = routes.agent_sessions.create(secret, "", ws, principal_id=uid)
    routes.agent_sessions.update(result["agent_id"], status="complete", answer=secret)
    result["org_agent_id"] = org_routes.org_sessions.create(secret, "", ws, principal_id=uid)
    org_routes.org_sessions.update(result["org_agent_id"], status="complete", answer=secret)
    invite_member(ws, f"invite-{label.lower()}@audit.invalid", "member")
    result["invite_id"] = row(
        "SELECT id FROM workspace_members WHERE workspace_id=? AND status='invited'", (ws,)
    )["id"]
    OAuthTokenVault(ws, uid).save("github", "fixture", "audit-account", "fixture-not-a-live-token")
    OAuthTokenVault(ws, uid).save("slack", "fixture", "audit-account", "fixture-not-a-live-token")
    return result


@pytest.fixture
def audit_state(graph, monkeypatch, request):
    # TestClient never enters lifespan: no real worker, maintenance, or model.
    monkeypatch.setattr(settings, "background_work_enabled", False)
    monkeypatch.setattr(settings, "connector_sync_worker_enabled", False)
    monkeypatch.setattr(settings, "api_rate_limit_enabled", False)
    monkeypatch.setattr(settings, "org_memory_execution_enabled", False)
    monkeypatch.setattr(settings, "allow_local_command_execution", False)
    monkeypatch.setattr(settings, "mcp_public_url", "http://127.0.0.1:9")
    monkeypatch.setattr(settings, "mcp_oauth_issuer_url", "http://127.0.0.1:9")
    monkeypatch.setattr(settings, "github_webhook_secret", "fixture-hmac")
    monkeypatch.setattr(settings, "slack_signing_secret", "fixture-hmac")
    monkeypatch.setattr(settings, "email_auth_enabled", False)
    monkeypatch.setattr(settings, "graph_backend", "memory")
    monkeypatch.setattr(
        settings, "repo_cache_dir", graph_root := settings.sqlite_path.parent / "repos"
    )
    assert not graph_root.exists()

    def blocked_http(self, request):
        raise httpx.ConnectError("Audit forbids external HTTP", request=request)

    async def blocked_async_http(self, request):
        raise httpx.ConnectError("Audit forbids external HTTP", request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", blocked_http)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", blocked_async_http)

    def no_socket(*args, **kwargs):
        raise OSError("Audit forbids external sockets")

    monkeypatch.setattr(socket, "create_connection", no_socket)

    def no_process(*args, **kwargs):
        raise RuntimeError("Audit forbids shell/agent execution")

    monkeypatch.setattr(subprocess, "run", no_process)
    monkeypatch.setattr(routes, "send_invite_email", lambda *args, **kwargs: None)
    a, b = _tenant("A", graph), _tenant("B", graph)
    member = create_dev_session("member-a2@audit.invalid", "A2")
    _insert(
        "workspace_members",
        id=new_id("member"),
        workspace_id=a["workspace_id"],
        user_id=member["user"]["id"],
        role="member",
        status="active",
    )
    ScopeService().add_member(a["open_team"], member["user"]["id"])
    a2 = issue_session(member["user"]["id"], a["workspace_id"])["token"]
    expired = issue_session(a["user_id"], a["workspace_id"])["token"]
    revoked = issue_session(a["user_id"], a["workspace_id"])["token"]
    with connect() as conn:
        conn.execute(
            "UPDATE sessions SET expires_at=? WHERE token_hash=?",
            ((datetime.now(UTC) - timedelta(days=1)).isoformat(), _hash_token(expired)),
        )
        conn.execute("DELETE FROM sessions WHERE token_hash=?", (_hash_token(revoked),))
    revoked_portable = _issue_portable_session(a["user_id"], a["workspace_id"])["token"]
    with connect() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash=?", (_hash_token(revoked_portable),))
    revoked_key = create_api_key("Revoked audit key", a["workspace_id"], a["user_id"])
    revoke_api_key(revoked_key["id"])
    read_token, _ = issue_access_token(
        client_id="audit-read",
        user_id=a["user_id"],
        workspace_id=a["workspace_id"],
        scopes=["read"],
    )
    oauth = register_mcp_client(
        "Audit public client", ["https://fixture.invalid/callback"], ["read", "write"]
    )
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "auth_dev_mode", False)
    return {
        "test_name": request.node.nodeid,
        "a": a,
        "b": b,
        "tokens": {
            "none": "",
            "b_session": b["session"],
            "b_key": b["api_key"],
            "a_member": a2,
            "a_key": a["api_key"],
            "read_oauth": read_token,
            "expired": expired,
            "revoked_session": revoked,
            "revoked_key": revoked_key["api_key"],
            "revoked_portable_session": revoked_portable,
        },
        "oauth_client": oauth,
    }


def _annotation(field: Any) -> Any:
    # FastAPI's ModelField dropped .type_/.required; FieldInfo has both forms.
    return field.field_info.annotation


def _value(name: str, state: dict, annotation: Any = str):
    a = state["a"]
    fixed = {
        **a,
        "repo_id": "repo:" + a["project_id"],
        "space_id": a["project_id"],
        "primary_space_id": a["project_id"],
        "object_id": a["task_id"],
        "person_id": a["user_id"],
        "briefing_id": a["context_event_id"],
        "assertion_ids": [a["assertion_id"]],
        "team_ids": [a["team_id"]],
        "space_ids": [a["project_id"]],
        "source_ids": [a["source_id"]],
        "source_memory_ids": [a["memory_id"]],
        "memory_ids": [a["memory_id"]],
        "query": "Find current company policy",
        "q": "policy",
        "question": "Find current company policy",
        "task": "Review the deployment policy",
        "objective": "Prepare release evidence",
        "name": "Audit probe",
        "title": "Audit probe",
        "summary": "Audit probe",
        "description": "Audit probe",
        "content": "AUDIT_WRITE_PROBE",
        "text": "AUDIT_WRITE_PROBE",
        "reason": "Authorization audit probe",
        "message": "AUDIT_WRITE_PROBE",
        "email": "probe@audit.invalid",
        "role": "owner",
        "created_by": a["user_id"],
        "resolved_by": a["user_id"],
        "actor": a["user_id"],
        "approved": True,
        "source_type": "report",
        "kind": "fact",
        "subject": "Audit probe",
        "outcome": "succeeded",
        "action": "used",
        "action_type": "used",
        "service_name": "audit-service",
        "channel_id": "C_AUDIT",
        "project_name": "Audit import",
        "repo_url_or_path": "https://github.com/audit-a/private",
        "background": True,
        "type": "manual",
        "diff": "+AUDIT_WRITE_PROBE",
        "resource_id": "audit-a/private",
        "cursor": {"repository": "audit-a/private"},
        "idempotency_key": "audit-probe",
        "arguments": {"channel_id": "C_AUDIT", "text": "AUDIT_WRITE_PROBE"},
        "output": {"evidence": "AUDIT_WRITE_PROBE"},
        "handoff": {"task": "Audit", "repository": "https://github.com/audit-a/private"},
        "operations": [],
        "depends_on": [],
        "checks": ["stale"],
        "url": "https://fixture.invalid/source",
        "base_url": "https://fixture.invalid/api",
        "server_url": "https://fixture.invalid/mcp",
        "redirect_uris": ["https://fixture.invalid/callback"],
        "scopes": ["read"],
        "redirect_uri": "https://fixture.invalid/callback",
        "client_id": state["oauth_client"]["client_id"],
        "response_type": "code",
        "code_challenge": "a" * 43,
        "code_challenge_method": "S256",
        "scope": "read",
        "state": "invalid-audit-state",
        "code": "000000",
        "consent": "invalid-consent",
        "decision": "allow",
        "grant_type": "authorization_code",
        "code_verifier": "b" * 43,
        "token": "invalid-audit-token",
        "token_budget": 500,
        "reset": False,
    }
    if get_origin(annotation) is Literal and fixed.get(name) not in get_args(annotation):
        return get_args(annotation)[0]
    if name in fixed:
        return fixed[name]
    if get_origin(annotation) is Literal:
        return get_args(annotation)[0]
    origin = get_origin(annotation)
    if origin is list:
        return []
    if origin is dict:
        return {}
    if annotation is bool:
        return False
    if annotation in {int, float}:
        return 1
    if inspect.isclass(annotation) and issubclass(annotation, BaseModel):
        return {
            k: _value(k, state, f.annotation)
            for k, f in annotation.model_fields.items()
            if f.is_required() or k in fixed
        }
    return "audit-fixture"


def _request_spec(route: APIRoute, state: dict) -> dict:
    a = state["a"]
    path_values = {p.name: _value(p.name, state) for p in route.dependant.path_params}
    if "provider" in path_values:
        path_values["provider"] = "slack" if "/tools/" in route.path else "github"
    if "tool_name" in path_values:
        path_values["tool_name"] = "send_message"
    if "name" in path_values:
        path_values["name"] = "pagerduty"
    if "run_id" in path_values:
        path_values["run_id"] = (
            a["activation_id"]
            if "/swarm/" in route.path
            else (
                a["org_agent_id"]
                if "/org/ask/" in route.path
                else a["agent_id"] if "/agent-sessions/" in route.path else a["execution_id"]
            )
        )
    if "job_id" in path_values:
        path_values["job_id"] = a["sync_id"] if "connector-sync" in route.path else a["job_id"]
    if "memory_id" in path_values and route.name in {"approve_memory", "reject_memory"}:
        path_values["memory_id"] = a["legacy_memory_id"]
    path = route.path.format(**path_values)
    query = {
        p.name: _value(p.name, state, _annotation(p))
        for p in route.dependant.query_params
        if p.field_info.is_required()
        or p.name
        in {
            "project_id",
            "workspace_id",
            "space_ids",
            "source_id",
            "primary_space_id",
            "person_id",
            "q",
            "query",
            "topic",
        }
    }
    for k in ("space_ids",):
        if k in query:
            query[k] = a["project_id"]
    if route.name in {"runbook_drift", "get_runbook"}:
        query.pop("project_id", None)  # Exercise ownership inferred from the real object ID.
    body = None
    form = None
    files = None
    if route.dependant.body_params:
        fields = route.dependant.body_params
        field = fields[0]
        if inspect.isclass(_annotation(field)) and issubclass(_annotation(field), BaseModel):
            body = _value("request", state, _annotation(field))
        else:
            form = {
                p.name: str(_value(p.name, state, _annotation(p)))
                for p in fields
                if p.name != "file"
            }
            if any(p.name == "file" for p in fields):
                files = {"file": ("audit.txt", b"AUDIT_WRITE_PROBE", "text/plain")}
    if route.name == "dynamic_client_registration":
        body = {
            "client_name": "Audit public client",
            "redirect_uris": ["https://fixture.invalid/callback"],
            "scope": "read",
        }
    if route.name.startswith("github_change_webhook") or route.name == "connector_webhook":
        body = {"repository": {"id": 99, "full_name": "audit-a/private", "default_branch": "main"}}
    return {"path": path, "query": query, "json": body, "data": form, "files": files}


def _snapshot(state):
    a = state["a"]
    pids = {a["project_id"], a["open_project"]}
    ids = {v for v in a.values() if isinstance(v, str)}
    output = {}
    with connect() as conn:
        for table in SNAPSHOT_TABLES:
            selected = []
            for record in conn.execute(f"SELECT * FROM {table}").fetchall():
                item = dict(record)
                relevant = (
                    item.get("workspace_id") == a["workspace_id"]
                    or item.get("project_id") in pids
                    or item.get("work_id") in {a["work_id"], a["open_work_id"]}
                    or item.get("id") in ids
                    or item.get("team_id") in {a["team_id"], a["open_team"]}
                    or item.get("created_by") == a["user_id"]
                )
                if relevant:
                    for k in ("last_used_at",):
                        item.pop(k, None)
                    selected.append(item)
            output[table] = sorted(selected, key=lambda x: json.dumps(x, sort_keys=True))
    return output


def _redact(value):
    if isinstance(value, dict):
        return {
            k: (
                "<redacted>"
                if k
                in {
                    "token",
                    "access_token",
                    "refresh_token",
                    "api_key",
                    "consent",
                    "code_verifier",
                    "code",
                    "Authorization",
                }
                else _redact(v)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact(v) for v in value]
    if isinstance(value, str):
        return re.sub(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", "<redacted-jwt>", value)
    return value


def _exercise(route, case, state, spec=None, suffix="") -> dict:
    spec = spec or _request_spec(route, state)
    before = _snapshot(state)
    token = state["tokens"][case]
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    # Deliberately do not enter TestClient: lifespan would start real workers.
    client = TestClient(app, raise_server_exceptions=False, follow_redirects=False)
    if case in {"b_session", "a_member", "expired", "revoked_session"}:
        client.cookies.set(settings.session_cookie_name, token)
    kwargs = {"params": spec["query"], "headers": headers}
    if spec.get("files"):
        kwargs.update(files=spec["files"], data=spec["data"])
    elif spec.get("data") is not None:
        kwargs["data"] = spec["data"]
    elif spec.get("json") is not None:
        kwargs["json"] = spec["json"]
    response = client.request(next(iter(sorted(route.methods))), spec["path"], **kwargs)
    after = _snapshot(state)
    changed = [table for table in SNAPSHOT_TABLES if before[table] != after[table]]
    text = response.text
    a = state["a"]
    id_markers = sorted(
        {
            value
            for key, value in a.items()
            if key.endswith("_id") and isinstance(value, str) and value in text
        }
    )
    content_markers = sorted(
        {
            marker
            for marker in (
                a["secret"],
                "AUTHZ_PRIVATE_A_PROJECT",
                "AUTHZ_PRIVATE_A_WORKSPACE",
                "AUTHZ_PRIVATE_A_KEY",
                "AUTHZ_PRIVATE_A_TEAM",
            )
            if marker in text
        }
    )
    if case in {"a_member", "a_key"}:
        # Team/workspace directory names and a key's own display name are
        # intentionally visible within that workspace; they are not source data.
        content_markers = [
            m for m in content_markers if m in {a["secret"], "AUTHZ_PRIVATE_A_PROJECT"}
        ]
    violations = []
    public = spec["path"] in PUBLIC_API_PATHS or spec["path"].startswith(
        ("/.well-known", "/oauth/", "/api/webhooks/")
    )
    if (
        case in {"none", "expired", "revoked_session", "revoked_key", "revoked_portable_session"}
        and not public
        and response.status_code != 401
    ):
        violations.append("invalid credential passed the authentication boundary")
    if case in {"b_session", "b_key", "a_member", "a_key"}:
        if 200 <= response.status_code < 300 and content_markers:
            violations.append("unauthorized private response content")
        if changed:
            violations.append("unauthorized changes to A's protected records")
    if (
        case == "read_oauth"
        and route.methods & {"POST", "DELETE", "PUT", "PATCH"}
        and route.name not in READ_POSTS | AUTH_FLOWS
        and not route.path.startswith("/api/webhooks/")
        and changed
    ):
        violations.append("read-only OAuth token mutated durable workspace state")
    record = {
        "test": state["test_name"],
        "variant": suffix,
        "route": route.path,
        "method": next(iter(sorted(route.methods))),
        "endpoint": route.name,
        "location": f"{inspect.getsourcefile(route.endpoint)}:{inspect.getsourcelines(route.endpoint)[1]}",
        "case": case,
        "request": _redact(spec),
        "status": response.status_code,
        "id_markers": id_markers,
        "content_markers": content_markers,
        "changed_tables": changed,
        "violations": violations,
        "response": _redact(
            response.json()
            if response.headers.get("content-type", "").startswith("application/json")
            else text[:12000]
        ),
    }
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(f"{route.path}:{case}:{suffix}".encode()).hexdigest()[:24]
    (EVIDENCE / f"{key}.json").write_text(json.dumps(record, indent=2, default=str))
    return record


@pytest.mark.parametrize("route", ROUTES, ids=lambda r: r.name + "--" + r.path)
@pytest.mark.parametrize("case", CASES)
def test_route_authz_matrix(audit_state, route, case):
    record = _exercise(route, case, audit_state)
    if case in {"a_member", "a_key"} and route.name in {
        "agent_session",
        "org_session",
        "ingest_job",
        "execution_run",
        "resolve_finding",
        "retire_learned_skill",
        "record_context_action",
        "record_context_outcome",
        "record_briefing_outcome",
    }:
        assert record["status"] in {403, 404}, json.dumps(record, indent=2, default=str)
    assert not record["violations"], json.dumps(record, indent=2, default=str)


def test_inventory_includes_every_scoped_route():
    assert len(ROUTES) == 201
    assert {module: sum(r.endpoint.__module__ == module for r in ROUTES) for module in MODULES} == {
        "app.api.routes": 161,
        "app.api.org_routes": 32,
        "app.auth.mcp_oauth": 8,
    }

    assert {r.endpoint.__module__ for r in API_ROUTES} == MODULES | {"app.main"}
    assert any(
        r.path == "/api/workspaces/{workspace_id}/members/{user_id}" and r.methods == {"DELETE"}
        for r in ROUTES
    )


def test_inventory_covers_standalone_mcp_write_routes():
    # Parse rather than importing the MCP server: no server startup, secrets, or HTTP.
    tree = ast.parse((ROOT / "mcp_server/server.py").read_text())
    writes = set()
    for node in ast.walk(tree):
        if (
            not isinstance(node, ast.Call)
            or not isinstance(node.func, ast.Name)
            or node.func.id != "call"
            or len(node.args) < 2
        ):
            continue
        method, path = node.args[:2]
        if not isinstance(method, ast.Constant) or method.value not in {
            "POST",
            "PUT",
            "PATCH",
            "DELETE",
        }:
            continue
        if isinstance(path, ast.Constant):
            template = path.value
        else:
            assert isinstance(path, ast.JoinedStr)
            template = "".join(
                part.value if isinstance(part, ast.Constant) else "{parameter}"
                for part in path.values
            )
        writes.add((method.value, template))
        assert any(
            method.value in route.methods and route.path_regex.fullmatch(template)
            for route in ROUTES
        ), template
    assert len(writes) == 13


SOURCE_ROUTES = tuple(
    r
    for r in ROUTES
    if r.name
    in {
        "project_context",
        "memory_units",
        "memory_unit",
        "memory_unit_related",
        "memory_source_revisions",
        "memory_change_sets",
        "company_profile",
        "project_memory_profile",
        "service_memory_profile",
        "list_memory_work",
        "get_memory_work",
        "list_memory_skills",
        "list_memory_artifacts",
        "provenance",
        "list_spaces",
        "get_space",
        "search_memory",
        "recent_changes",
        "decisions",
        "tasks",
        "task_dependencies",
        "people",
        "owner",
        "reasoning_chain",
        "dependency_graph",
        "blockers",
        "conflicts",
        "stale",
        "readiness",
    }
)


@pytest.mark.parametrize("route", SOURCE_ROUTES, ids=lambda r: r.name + "--" + r.path)
@pytest.mark.parametrize("case", ["a_member", "a_key"])
def test_source_scope_inside_visible_project(audit_state, route, case):
    state = {**audit_state, "a": dict(audit_state["a"])}
    for key in (
        "project_id",
        "source_id",
        "memory_id",
        "revision_id",
        "change_id",
        "work_id",
        "step_id",
        "task_id",
        "job_id",
    ):
        candidate = "open_" + key if key != "project_id" else "open_project"
        if candidate in state["a"]:
            state["a"][key] = state["a"][candidate]
    spec = _request_spec(route, state)
    if route.name == "memory_source_revisions":
        spec["query"].pop("source_id", None)
    record = _exercise(route, case, state, spec, suffix="visible-project-private-source")
    assert record["status"] < 500, json.dumps(record, indent=2, default=str)
    assert not record["violations"], json.dumps(record, indent=2, default=str)


UNFILTERED_LISTS = tuple(
    r
    for r in ROUTES
    if r.name
    in {
        "ingest_jobs",
        "outcome_training_export",
        "outcome_loop_stats",
        "list_memory_work",
        "learned_skills",
        "execution_runs",
        "semantic_changes",
        "all_actions",
        "pending_actions",
        "audit_log",
        "list_runbooks",
    }
)


@pytest.mark.parametrize("route", UNFILTERED_LISTS, ids=lambda r: r.name)
@pytest.mark.parametrize("case", ["b_session", "b_key", "a_member", "a_key"])
def test_lists_without_project_filter_do_not_leak_private_objects(audit_state, route, case):
    spec = _request_spec(route, audit_state)
    spec["query"].pop("project_id", None)
    record = _exercise(route, case, audit_state, spec, suffix="project-filter-omitted")
    assert not record["violations"], json.dumps(record, indent=2, default=str)


def _route(name):
    return next(r for r in ROUTES if r.name == name)


def test_outcome_cannot_reference_another_tenants_action(audit_state):
    state = audit_state
    spec = _request_spec(_route("record_context_outcome"), state)
    spec["json"] = {
        "context_event_id": state["b"]["context_event_id"],
        "outcome": "succeeded",
        "action_event_id": state["a"]["action_event_id"],
    }
    record = _exercise(
        _route("record_context_outcome"),
        "b_session",
        state,
        spec,
        suffix="foreign-action-reference",
    )
    assert record["status"] in {400, 403, 404, 422}, json.dumps(record, indent=2, default=str)


def test_artifact_cannot_reference_foreign_source_and_memory_ids(audit_state):
    state = audit_state
    spec = _request_spec(_route("save_memory_artifact"), state)
    spec["json"]["project_id"] = state["b"]["project_id"]
    record = _exercise(
        _route("save_memory_artifact"),
        "b_session",
        state,
        spec,
        suffix="foreign-source-memory-reference",
    )
    assert record["status"] in {400, 403, 404, 422}, json.dumps(record, indent=2, default=str)


def test_team_parent_cannot_belong_to_another_workspace(audit_state):
    state = audit_state
    spec = _request_spec(_route("create_workspace_team"), state)
    spec["path"] = f"/api/workspaces/{state['b']['workspace_id']}/teams"
    spec["json"] = {"name": "Audit nested team", "parent_team_id": state["a"]["team_id"]}
    record = _exercise(
        _route("create_workspace_team"), "b_session", state, spec, suffix="foreign-parent-team"
    )
    assert record["status"] in {400, 403, 404, 422}, json.dumps(record, indent=2, default=str)


def test_revoked_portable_session_cannot_reactivate_removed_membership(audit_state):
    state = audit_state
    a = state["a"]
    with connect() as conn:
        conn.execute(
            "UPDATE workspace_members SET status='removed' WHERE workspace_id=? AND user_id=?",
            (a["workspace_id"], a["user_id"]),
        )
    record = _exercise(
        _route("list_projects"), "revoked_portable_session", state, suffix="membership-removed"
    )
    assert record["status"] == 401, json.dumps(record, indent=2, default=str)
    assert (
        row(
            "SELECT status FROM workspace_members WHERE workspace_id=? AND user_id=?",
            (a["workspace_id"], a["user_id"]),
        )["status"]
        == "removed"
    )


def test_a_read_scoped_agent_cannot_execute_its_own_connector_request(audit_state, monkeypatch):
    state = audit_state
    token, _ = issue_access_token(
        client_id="agent",
        user_id=state["a"]["user_id"],
        workspace_id=state["a"]["workspace_id"],
        scopes=["read", "write"],
    )
    client = TestClient(app, raise_server_exceptions=False)
    request = client.post(
        "/api/connectors/slack/tools/send_message",
        json={
            "arguments": {"channel_id": "C_AUDIT", "text": "AUDIT_WRITE_PROBE"},
            "idempotency_key": "self-approval-audit",
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert request.status_code == 200, request.text
    call = request.json()
    # Stub only the provider side effect; all token, route, approval and storage
    # logic remains real. This can never send a Slack message.
    from app.connectors.slack import SlackConnector

    executed = []

    def post_message(self, *args, **kwargs):
        executed.append(True)
        return {
            "channel_id": "C_AUDIT",
            "message_ts": "fixture",
            "source_url": "https://fixture.invalid/slack",
        }

    monkeypatch.setattr(SlackConnector, "post_message", post_message)
    spec = _request_spec(_route("resolve_connector_tool_call"), state)
    spec["path"] = f"/api/connector-tool-calls/{call['id']}/resolve"
    spec["json"] = {"approved": True}
    record = _exercise(
        _route("resolve_connector_tool_call"),
        "read_oauth",
        state,
        spec,
        suffix="agent-self-approval",
    )
    assert not executed and record["status"] in {401, 403}, json.dumps(
        record, indent=2, default=str
    )


def test_api_keys_cannot_supply_a_human_work_approval(audit_state):
    state = audit_state
    a = state["a"]
    work = _insert(
        "memory_work",
        id=new_id("work"),
        workspace_id=a["workspace_id"],
        project_id=a["open_project"],
        objective="Audit harmless draft",
        status="awaiting_approval",
        requested_by="Agent key one",
        context_json="{}",
    )
    step = _insert(
        "memory_work_steps",
        id=new_id("step"),
        work_id=work,
        position=1,
        step_type="connector_action",
        title="Audit draft",
        description="Audit draft",
        status="pending_approval",
        approval_required=1,
        connector="email",
    )
    # Two keys were issued by the same real user. Changing the credential label
    # must not turn an agent into a human approver.
    key = create_api_key("Agent key two", a["workspace_id"], a["user_id"])
    state = {**state, "tokens": {**state["tokens"], "a_key": key["api_key"]}}
    spec = _request_spec(_route("resolve_memory_work_step"), state)
    spec["path"] = f"/api/work/{work}/steps/{step}/resolve"
    spec["json"] = {"approved": True}
    record = _exercise(
        _route("resolve_memory_work_step"), "a_key", state, spec, suffix="agent-key-work-approval"
    )
    assert record["status"] in {401, 403}, json.dumps(record, indent=2, default=str)


@pytest.mark.parametrize("role", ["member", "admin", "owner"])
def test_allowed_team_members_and_admins_keep_scoped_reads(audit_state, role):
    state, a = audit_state, audit_state["a"]
    token = state["tokens"]["a_member"]
    principal = routes._authenticate(f"Bearer {token}")
    if role == "member":
        ScopeService().add_member(a["team_id"], principal["id"])
        ScopeService().assign_project(a["project_id"], a["team_id"], "write")
    elif role == "admin":
        with connect() as conn:
            conn.execute(
                "UPDATE workspace_members SET role='admin' WHERE workspace_id=? AND user_id=?",
                (a["workspace_id"], principal["id"]),
            )
    else:
        token = a["session"]
    client = TestClient(app, raise_server_exceptions=False)
    headers = {"Authorization": f"Bearer {token}"}
    for name in (
        "recent_changes",
        "decisions",
        "tasks",
        "task_dependencies",
        "readiness",
        "project_context",
        "provenance",
        "reasoning_chain",
        "get_space",
        "dependency_graph",
        "memory_source_revisions",
        "list_memory_work",
        "get_memory_work",
        "list_plans",
        "list_watches",
        "ingest_job",
        "execution_run",
    ):
        route = _route(name)
        spec = _request_spec(route, state)
        response = client.get(spec["path"], params=spec["query"], headers=headers)
        assert response.status_code == 200, (role, route.path, response.text)
        if name in {
            "list_plans",
            "list_watches",
            "ingest_job",
            "execution_run",
            "list_memory_work",
            "provenance",
        }:
            assert a["secret"] in response.text, (role, route.path, response.text)


@pytest.mark.parametrize(
    "name",
    [
        "record_context_action",
        "record_context_outcome",
        "record_briefing_outcome",
        "retire_learned_skill",
        "resolve_finding",
    ],
)
def test_team_member_can_mutate_authorized_objects(audit_state, name):
    state, a = audit_state, audit_state["a"]
    principal = routes._authenticate(f"Bearer {state['tokens']['a_member']}")
    ScopeService().add_member(a["team_id"], principal["id"])
    ScopeService().assign_project(a["project_id"], a["team_id"], "write")
    route = _route(name)
    spec = _request_spec(route, state)
    response = TestClient(app, raise_server_exceptions=False).post(
        spec["path"],
        params=spec["query"],
        json=spec["json"],
        headers={"Authorization": f"Bearer {state['tokens']['a_member']}"},
    )
    assert response.status_code == 200, (name, response.text)


@pytest.mark.parametrize("case", ["a_member", "a_key"])
def test_source_restricted_context_cannot_be_mutated_in_visible_project(audit_state, case):
    state, a = audit_state, audit_state["a"]
    for name, field in (
        ("record_context_action", "context_event_id"),
        ("record_context_outcome", "context_event_id"),
        ("record_briefing_outcome", "briefing_id"),
    ):
        route = _route(name)
        spec = _request_spec(route, state)
        spec["json"][field] = a["open_context_event_id"]
        if "action_event_id" in spec["json"]:
            spec["json"]["action_event_id"] = a["open_action_event_id"]
        record = _exercise(route, case, state, spec, suffix="visible-project-context-mutation")
        assert record["status"] in {403, 404}, record
        assert not record["changed_tables"], record


@pytest.mark.parametrize("case", ["a_member", "a_key"])
def test_unscoped_memory_and_work_are_visible_before_limit(audit_state, case):
    state, a = audit_state, audit_state["a"]
    public = routes.company_memory.create(
        a["open_project"], "fact", "Public memory", "Visible content", [], 1.0, {}
    )
    public_work = _insert(
        "memory_work",
        id=new_id("work"),
        workspace_id=a["workspace_id"],
        project_id=a["open_project"],
        objective="Public work",
        context_json="{}",
    )
    with connect() as conn:
        conn.execute("UPDATE memory_units SET updated_at='9999' WHERE id=?", (a["open_memory_id"],))
        conn.execute("UPDATE memory_work SET created_at='9999' WHERE id=?", (a["open_work_id"],))
    principal = routes._authenticate(f"Bearer {state['tokens'][case]}")
    memories = routes.company_memory.list(
        a["open_project"], limit=1, allowed_team_ids=routes._principal_team_ids(principal)
    )
    assert [m["id"] for m in memories] == [public["id"]]
    response = TestClient(app, raise_server_exceptions=False).get(
        "/api/work",
        params={"project_id": a["open_project"], "limit": 1},
        headers={"Authorization": f"Bearer {state['tokens'][case]}"},
    )
    assert response.status_code == 200, response.text
    assert [w["id"] for w in response.json()] == [public_work]


@pytest.mark.parametrize("persisted", [False, True])
def test_agent_trace_is_private_to_requester_and_admin(audit_state, persisted):
    state, a = audit_state, audit_state["a"]
    principal = routes._authenticate(f"Bearer {state['tokens']['a_member']}")
    store = org_routes.org_sessions if persisted else routes.agent_sessions
    run_id = store.create(
        "Caller private trace", "", a["workspace_id"], principal_id=principal["id"]
    )
    store.update(run_id, status="complete", answer="Caller private result")
    path = f"/api/org/ask/{run_id}" if persisted else f"/api/webmcp/agent-sessions/{run_id}"
    client = TestClient(app, raise_server_exceptions=False)
    for token in (state["tokens"]["a_member"], a["session"]):
        assert client.get(path, headers={"Authorization": f"Bearer {token}"}).status_code == 200
    assert client.get(
        path, headers={"Authorization": f"Bearer {state['tokens']['a_key']}"}
    ).status_code in {403, 404}


def test_existing_ingestion_jobs_gain_team_scope_without_losing_results(tmp_path):
    from app.core.database import SCHEMA, _migrate_columns

    with sqlite3.connect(tmp_path / "old.db") as conn:
        conn.executescript(SCHEMA.replace(", team_ids_json TEXT", ""))
        conn.execute(
            "INSERT INTO ingestion_jobs (id,source,source_ref,status,created_at,updated_at,result_json) VALUES ('legacy','upload','old','succeeded','old','old','{\"content\":\"preserved\"}')"
        )
        _migrate_columns(conn)
        _migrate_columns(conn)
        assert conn.execute(
            "SELECT result_json,team_ids_json FROM ingestion_jobs WHERE id='legacy'"
        ).fetchone() == ('{"content":"preserved"}', None)


@pytest.mark.parametrize("case", ["a_member", "a_key"])
def test_pending_ingestion_job_keeps_requested_team_scope(audit_state, case):
    state, a = audit_state, audit_state["a"]
    job = routes._create_job(
        "upload", a["secret"], a["open_project"], a["workspace_id"], team_ids=[a["team_id"]]
    )
    client = TestClient(app, raise_server_exceptions=False)
    path = f"/api/ingest/jobs/{job}"
    response = client.get(path, headers={"Authorization": f"Bearer {state['tokens'][case]}"})
    assert response.status_code in {403, 404}, response.text
    assert client.get(path, headers={"Authorization": f"Bearer {a['session']}"}).status_code == 200
