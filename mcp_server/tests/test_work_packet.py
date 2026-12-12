"""orgmemory_get_work returns a compact packet unless the caller asks for full detail."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import server  # noqa: E402

PACKET = {
    "id": "work_1",
    "context": {"evidence": [{"source_title": "Release plan", "source_url": "https://test/plan"}]},
}

CREATED_WORK = {
    "id": "work_new",
    "objective": "Prepare the release readiness brief from GitHub and remembered decisions.",
    "status": "assigned",
    "steps": [
        {
            "id": "step_1",
            "title": "Collect the release checklist",
            "output": {"sources": ["source"] * 500},
        },
        {
            "id": "step_2",
            "title": "Draft the brief",
            "output": {"artifact": {"revisions": [{"content": "# Brief\n\nRelease is ready.\n"}]}},
        },
    ],
    "context": {"evidence": [{"exact_chunk": "x" * 90_000}], "retrieval_trace": {}},
    "agent_packet": {"constraints": ["Use only authorized context."] * 100},
}


def _call(
    monkeypatch,
    arguments,
    *,
    tool="orgmemory_get_work",
    scopes=("read",),
    payload=None,
):
    monkeypatch.setattr(
        server, "get_access_token", lambda: SimpleNamespace(token="t", scopes=list(scopes))
    )
    seen = {}
    response = PACKET if payload is None else payload

    def request(method, url, **kwargs):
        seen["method"] = method
        seen["url"] = url
        return httpx.Response(200, json=response, request=httpx.Request(method, url))

    monkeypatch.setattr(server.httpx, "request", request)
    result = asyncio.run(server.mcp.call_tool(tool, arguments))
    content = result[0] if isinstance(result, tuple) else result
    return content, seen


def test_get_work_defaults_to_the_compact_packet(monkeypatch):
    content, seen = _call(monkeypatch, {"work_id": "work_1"})

    assert seen["method"] == "GET"
    assert seen["url"].endswith("/api/work/work_1?detail=compact")
    assert len(content) == 1
    assert json.loads(content[0].text) == PACKET


def test_get_work_full_detail_is_requested_explicitly(monkeypatch):
    content, seen = _call(monkeypatch, {"work_id": "work_1", "detail": "full"})

    assert seen["url"].endswith("/api/work/work_1?detail=full")
    assert len(content) == 1


def test_get_work_rejects_an_unknown_detail_without_calling_the_api(monkeypatch):
    monkeypatch.setattr(
        server.httpx,
        "request",
        lambda *args, **kwargs: pytest.fail("the API should not be called"),
    )

    with pytest.raises(ValueError, match="detail"):
        server.orgmemory_get_work("work_1", detail="raw")


def test_create_work_returns_only_the_id_objective_titles_and_brief(monkeypatch):
    content, seen = _call(
        monkeypatch,
        {"project_id": "prj_x", "objective": "Prepare the release brief", "worker": "DeepSeek"},
        tool="orgmemory_create_work",
        scopes=("write",),
        payload=CREATED_WORK,
    )

    assert seen["method"] == "POST"
    assert json.loads(content[0].text) == {
        "id": "work_new",
        "objective": CREATED_WORK["objective"],
        "steps": ["Collect the release checklist", "Draft the brief"],
        "brief": "# Brief\n\nRelease is ready.",
    }
    assert len(content[0].text.encode("utf-8")) < 16 * 1024


def test_create_work_shrinks_an_oversized_result_but_keeps_every_step_title(monkeypatch):
    oversized = {
        **CREATED_WORK,
        "objective": "Objective. " * 3_000,
        "steps": [
            CREATED_WORK["steps"][0],
            {
                "id": "step_2",
                "title": "Draft the brief",
                "output": {"artifact": {"revisions": [{"content": "brief. " * 10_000}]}},
            },
        ],
    }
    content, _seen = _call(
        monkeypatch,
        {"project_id": "prj_x", "objective": "Prepare the release brief"},
        tool="orgmemory_create_work",
        scopes=("write",),
        payload=oversized,
    )
    body = json.loads(content[0].text)

    assert body["steps"] == ["Collect the release checklist", "Draft the brief"]
    assert body["objective"].endswith("…")
    assert body["brief"].endswith("…")
    assert len(content[0].text.encode("utf-8")) < 16 * 1024


def test_create_work_passes_through_a_response_that_is_not_a_work_packet():
    receipt = {"job_id": "job_1", "status": "running"}

    assert server._compact_created_work(receipt) == receipt
