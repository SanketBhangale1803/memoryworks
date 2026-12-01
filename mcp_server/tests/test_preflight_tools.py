from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import server  # noqa: E402


BRIEFING = {
    "briefing_id": "ctx_preflight",
    "task": "raise the payments worker limit",
    "service": "payments",
    "project_id": "prj_payments",
    "verdict": "requires_approval",
    "headline": "A prior incident and decision apply.",
    "consequential_action": "raising a limit",
    "must_read": [],
    "constraints": [],
    "prior_incidents": [],
    "blast_radius": [],
    "procedures": [],
    "precedents": [],
    "requires_approval": ["Raising a limit is consequential"],
    "safe_actions": ["Inspect the current configuration"],
    "open_questions": [],
    "memory_count": 2,
}


def _response(payload: dict, path: str) -> httpx.Response:
    return httpx.Response(
        200,
        json=payload,
        request=httpx.Request("POST", f"https://memory.test{path}"),
    )


def test_default_catalog_exposes_preflight_and_hides_legacy_tools() -> None:
    tools = asyncio.run(server.mcp.list_tools())
    by_name = {tool.name: tool for tool in tools}

    assert "get_orgmemory_briefing" in by_name
    assert "record_orgmemory_outcome" in by_name
    assert not any(name.startswith("runbook_") for name in by_name)
    assert by_name["get_orgmemory_briefing"].annotations.readOnlyHint is True
    assert by_name["record_orgmemory_outcome"].annotations.idempotentHint is False


REPO = Path(__file__).resolve().parents[2]
_TOOL_NAME = re.compile(
    r"\b(?:get_orgmemory_briefing|record_orgmemory_outcome|orgmemory_[a-z_]+)\b"
)


def _documented_tools(text: str) -> set[str]:
    return set(_TOOL_NAME.findall(text))


def test_documented_catalog_matches_the_registered_tools() -> None:
    registered = {tool.name for tool in asyncio.run(server.mcp.list_tools())}
    mcp_doc = (REPO / "docs" / "MCP.md").read_text()
    tables = "\n".join(line for line in mcp_doc.splitlines() if line.startswith("|"))
    assert _documented_tools(tables) == registered

    readme = (REPO / "README.md").read_text()
    section = readme.split("Hosted and self-hosted servers register the same tools:", 1)[1]
    listing = section.split("```text", 1)[1].split("```", 1)[0]
    assert _documented_tools(listing) == registered
    frontend = (
        (REPO / "frontend/app/docs/page.tsx")
        .read_text()
        .split("const hostedTools = [", 1)[1]
        .split("] as const;", 1)[0]
    )
    assert _documented_tools(frontend) == registered
    assert _documented_tools((REPO / "frontend/public/llms.txt").read_text()) == registered


WRITE_TOOLS = [
    (
        "orgmemory_ingest_github_repo",
        {"repo_url_or_path": "acme/api", "project_name": "API"},
        "/api/ingest/github",
    ),
    (
        "orgmemory_ingest_slack_channel",
        {"project_id": "prj_api", "channel_id": "C_API"},
        "/api/ingest/slack",
    ),
    (
        "orgmemory_upload_source",
        {
            "project_id": "prj_api",
            "source_type": "doc",
            "title": "API",
            "content": "API policy",
        },
        "/api/ingest/upload",
    ),
    (
        "orgmemory_compile_skill",
        {"project_id": "prj_api", "name": "API release"},
        "/api/memory/skills/compile",
    ),
    (
        "orgmemory_create_work",
        {"project_id": "prj_api", "objective": "Prepare a release"},
        "/api/work",
    ),
    (
        "orgmemory_complete_work_step",
        {"work_id": "work_api", "step_id": "step_api", "output": {"result": "done"}},
        "/api/work/work_api/steps/step_api/complete",
    ),
]


def test_memory_changing_tools_are_registered_and_approvals_are_not() -> None:
    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    for name, _, _ in WRITE_TOOLS:
        tool = tools[name]
        assert tool.annotations.readOnlyHint is False
        assert tool.annotations.destructiveHint is False
        assert tool.meta["orgmemory/toolKind"] == "write"
    assert "orgmemory_resolve_work_step" not in tools


@pytest.mark.parametrize("name,arguments,path", WRITE_TOOLS)
def test_memory_writes_request_write_scope_explicitly(monkeypatch, name, arguments, path):
    seen = {}

    def call(method, target, payload, *, required_scope=None):
        seen.update(method=method, path=target, scope=required_scope)
        return {"ok": True}

    monkeypatch.setattr(server, "call", call)
    assert getattr(server, name)(**arguments) == {"ok": True}
    assert seen == {"method": "POST", "path": path, "scope": "write"}


@pytest.mark.parametrize("name,arguments,path", WRITE_TOOLS)
def test_memory_writes_reject_read_tokens_before_http(monkeypatch, name, arguments, path):
    monkeypatch.setattr(
        server,
        "get_access_token",
        lambda: SimpleNamespace(token="read-only", scopes=["read"]),
    )

    def no_http(*args, **kwargs):
        pytest.fail("read-only token reached HTTP")

    monkeypatch.setattr(server.httpx, "request", no_http)
    with pytest.raises(PermissionError, match="write"):
        getattr(server, name)(**arguments)


@pytest.mark.parametrize("name,arguments,path", WRITE_TOOLS)
@pytest.mark.parametrize("transport", ["oauth", "stdio"])
def test_registered_write_tools_forward_authorized_calls(
    monkeypatch, name, arguments, path, transport
):
    monkeypatch.setattr(server, "API_KEY", "local-workspace-key")
    monkeypatch.setattr(
        server,
        "get_access_token",
        lambda: (
            SimpleNamespace(token="write-token", scopes=["read", "write"])
            if transport == "oauth"
            else None
        ),
    )
    receipt = {"job_id": "job_fixture", "status": "running"}
    seen = {}

    def request(method, url, **kwargs):
        seen.update(method=method, url=url, **kwargs)
        return _response(receipt, path)

    monkeypatch.setattr(server.httpx, "request", request)
    result = asyncio.run(server.mcp.call_tool(name, arguments))
    content = result[0] if isinstance(result, tuple) else result
    assert json.loads(content[0].text) == receipt
    assert seen["method"] == "POST"
    assert seen["url"].endswith(path)
    assert seen["headers"] == {
        "Authorization": "Bearer "
        + ("write-token" if transport == "oauth" else "local-workspace-key")
    }
    if name.startswith("orgmemory_ingest_") or name == "orgmemory_upload_source":
        assert seen["json"]["background"] is True
    if name == "orgmemory_ingest_github_repo":
        assert seen["json"]["repo_url_or_path"] == "https://github.com/acme/api"


@pytest.mark.parametrize(
    "source",
    [
        "/etc",
        "~/secrets",
        "../repo",
        "file:///etc",
        "git@github.com:acme/api",
        "https://github.com.evil/acme/api",
        "https://user:secret@github.com/acme/api",
        "https://github.com/acme/api/tree/main",
        "https://github.com/acme/api?token=secret",
        "acme/..",
        "acme/api\n--upload-pack=evil",
        r"C:\repos\api",
    ],
)
def test_mcp_github_import_rejects_non_repository_inputs_before_call(monkeypatch, source):
    def no_call(*args, **kwargs):
        pytest.fail("invalid repository reached the backend")

    monkeypatch.setattr(server, "call", no_call)
    with pytest.raises(ValueError, match="GitHub"):
        server.orgmemory_ingest_github_repo(source, "API")


@pytest.mark.parametrize(
    "source",
    ["acme/api", "https://github.com/acme/api", "https://github.com/acme/api.git/"],
)
def test_mcp_github_import_normalizes_remote_sources(monkeypatch, source):
    seen = {}

    def call(method, path, payload, **kwargs):
        seen.update(payload)
        return {"job_id": "job_fixture"}

    monkeypatch.setattr(server, "call", call)
    assert server.orgmemory_ingest_github_repo(source, "API") == {"job_id": "job_fixture"}
    assert seen["repo_url_or_path"] == "https://github.com/acme/api"
    assert seen["background"] is True


def test_briefing_uses_read_scope_and_preserves_the_backend_payload(
    monkeypatch,
) -> None:
    seen: dict = {}
    monkeypatch.setattr(
        server,
        "get_access_token",
        lambda: SimpleNamespace(token="oauth_read", scopes=["read"]),
    )

    def request(method: str, url: str, **kwargs) -> httpx.Response:
        seen.update(method=method, url=url, **kwargs)
        return _response(BRIEFING, "/api/briefings")

    monkeypatch.setattr(server.httpx, "request", request)

    result = server.get_orgmemory_briefing(
        "raise the payments worker limit",
        service="payments",
        project_id="prj_payments",
        surface="cursor",
    )

    assert result == BRIEFING
    assert result["briefing_id"] == "ctx_preflight"
    assert seen["method"] == "POST"
    assert seen["url"].endswith("/api/briefings")
    assert seen["headers"]["Authorization"] == "Bearer oauth_read"
    assert seen["json"] == {
        "task": "raise the payments worker limit",
        "service": "payments",
        "project_id": "prj_payments",
        "surface": "cursor",
    }


def test_outcome_requires_write_scope_and_closes_the_same_briefing(monkeypatch) -> None:
    receipt = {
        "briefing_id": "ctx_preflight",
        "action": {"id": "act_1", "action_type": "plan_changed"},
        "outcome": {"id": "out_1", "outcome": "succeeded", "reward": 1.0},
        "recorded": True,
    }
    seen: dict = {}
    monkeypatch.setattr(
        server,
        "get_access_token",
        lambda: SimpleNamespace(token="oauth_write", scopes=["write"]),
    )

    def request(method: str, url: str, **kwargs) -> httpx.Response:
        seen.update(method=method, url=url, **kwargs)
        return _response(receipt, "/api/briefings/outcome")

    monkeypatch.setattr(server.httpx, "request", request)

    result = server.record_orgmemory_outcome(
        "ctx_preflight",
        "plan_changed",
        "succeeded",
        target="acme/payments#418",
        surface="cursor",
        reason="The safer limit passed the scoped checks.",
        detail={"verification_scope": "test"},
    )

    assert result["briefing_id"] == "ctx_preflight"
    assert result["recorded"] is True
    assert seen["url"].endswith("/api/briefings/outcome")
    assert seen["json"]["detail"] == {"verification_scope": "test"}


def test_outcome_rejects_a_read_only_oauth_token(monkeypatch) -> None:
    monkeypatch.setattr(
        server,
        "get_access_token",
        lambda: SimpleNamespace(token="oauth_read", scopes=["read"]),
    )

    try:
        server.record_orgmemory_outcome("ctx_preflight", "used", "unknown")
    except PermissionError as exc:
        assert "write" in str(exc)
    else:  # pragma: no cover - a network call here would violate the tool contract
        raise AssertionError("read-only token unexpectedly reported an outcome")


def test_an_agent_can_follow_a_queued_import_to_completion(monkeypatch) -> None:
    seen: dict = {}
    monkeypatch.setattr(
        server,
        "get_access_token",
        lambda: SimpleNamespace(token="oauth_read", scopes=["read"]),
    )

    def request(method: str, url: str, **kwargs) -> httpx.Response:
        seen.update(method=method, url=url, **kwargs)
        return _response({"id": "job_1", "status": "completed"}, "/api/ingest/jobs/job_1")

    monkeypatch.setattr(server.httpx, "request", request)

    result = server.orgmemory_get_ingestion_job("job_1")

    assert result["status"] == "completed"
    assert seen["method"] == "GET"
    assert seen["url"].endswith("/api/ingest/jobs/job_1")
    assert seen["headers"]["Authorization"] == "Bearer oauth_read"

    server.orgmemory_get_ingestion_job("../keys")
    assert seen["url"].endswith("/api/ingest/jobs/..%2Fkeys")
