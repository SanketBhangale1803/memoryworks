"""List tools return one object, so MCP clients that read only the first content
block still see every item (a three-item work list used to arrive as one)."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import server  # noqa: E402

WORK = [
    {
        "id": f"work_{index}",
        "objective": f"[Worker{index}] task {index}",
        "status": "completed",
        "project_id": "prj_x",
        "created_at": "2026-12-09T00:00:00+00:00",
        "updated_at": "2026-12-09T00:00:00+00:00",
        "steps": [
            {"id": "s1", "output": {"sources": ["a"] * 50}},
            {
                "id": "s2",
                "output": {"artifact": {"revisions": [{"content": f"# Brief {index}\n" * 3}]}},
            },
        ],
        "context": {"retrieval_trace": "x" * 20_000},
    }
    for index in range(3)
]


def _call(monkeypatch, name, arguments, payload, *, scope="read", requests=None):
    monkeypatch.setattr(
        server, "get_access_token", lambda: SimpleNamespace(token="t", scopes=[scope])
    )

    def request(method, url, **kwargs):
        if requests is not None:
            requests.append((method, httpx.URL(url).path, kwargs["json"]))
        return httpx.Response(200, json=payload, request=httpx.Request(method, url))

    monkeypatch.setattr(server.httpx, "request", request)
    result = asyncio.run(server.mcp.call_tool(name, arguments))
    return result[0] if isinstance(result, tuple) else result


def test_list_work_arrives_as_one_block_with_every_item(monkeypatch):
    content = _call(monkeypatch, "orgmemory_list_work", {"project_id": "prj_x"}, WORK)

    assert len(content) == 1, "one content block, whatever the number of items"
    body = json.loads(content[0].text)
    assert body["count"] == 3
    assert [item["id"] for item in body["items"]] == ["work_0", "work_1", "work_2"]


def test_list_work_items_are_summaries_with_the_brief(monkeypatch):
    content = _call(monkeypatch, "orgmemory_list_work", {}, WORK)
    item = json.loads(content[0].text)["items"][0]

    assert item["brief"].startswith("# Brief 0")
    assert "steps" not in item and "context" not in item
    assert len(content[0].text) < 3_000


def test_list_work_summaries_show_worker_and_status(monkeypatch):
    work = [dict(WORK[0], worker="GPT", status="assigned"), WORK[1]]
    content = _call(monkeypatch, "orgmemory_list_work", {}, work)
    first, second = json.loads(content[0].text)["items"]
    assert (first["worker"], first["status"]) == ("GPT", "assigned")
    assert (second["worker"], second["status"]) == ("", "completed")


def test_create_and_complete_work_forward_assignment_and_failure(monkeypatch):
    requests = []
    _call(
        monkeypatch,
        "orgmemory_create_work",
        {"project_id": "prj_x", "objective": "Prepare brief", "worker": "GPT"},
        {"id": "work_x", "worker": "GPT", "status": "assigned"},
        scope="write",
        requests=requests,
    )
    _call(
        monkeypatch,
        "orgmemory_complete_work_step",
        {"work_id": "work_x", "step_id": "step_x", "output": {"outcome": "failed"}},
        {"id": "work_x", "status": "failed"},
        scope="write",
        requests=requests,
    )
    assert requests == [
        (
            "POST",
            "/api/work",
            {"project_id": "prj_x", "objective": "Prepare brief", "worker": "GPT"},
        ),
        ("POST", "/api/work/work_x/steps/step_x/complete", {"output": {"outcome": "failed"}}),
    ]


def test_other_list_tools_return_one_object(monkeypatch):
    content = _call(
        monkeypatch, "orgmemory_search_memories", {"project_id": "prj_x"}, [{"id": 1}, {"id": 2}]
    )

    assert len(content) == 1
    assert json.loads(content[0].text) == {
        "items": [{"id": 1}, {"id": 2}],
        "count": 2,
        "total": 2,
    }


def test_memory_search_is_bounded_and_compact(monkeypatch):
    memories = [
        {
            "id": f"mem_{n}",
            "type": "incident",
            "content": f"Incident {n}",
            "workspace_id": "wsp_x",
            "project_id": "prj_x",
            "created_at": "2026-12-13",
            "updated_at": "2026-12-13",
            "valid_to": None,
            "is_latest": True,
        }
        for n in range(60)
    ]
    content = _call(
        monkeypatch,
        "orgmemory_search_memories",
        {"project_id": "prj_x", "memory_type": "incident", "limit": 10},
        memories,
    )

    result = json.loads(content[0].text)
    assert result["count"] == 10 and result["total"] == 60
    assert result["items"][0] == {"id": "mem_0", "type": "incident", "content": "Incident 0"}


def test_completing_a_step_returns_a_receipt_not_the_packet(monkeypatch):
    packet = {
        **WORK[0],
        "objective": "[GPT] " + "long brief " * 200,
        "worker": "GPT",
        "status": "in_review",
        "steps": [
            {
                "id": "s3",
                "step_type": "worker_execution",
                "title": "Execute assigned work",
                "status": "completed",
                "output": {"artifact": "x" * 50_000},
            }
        ],
        "agent_packet": {"context": "x" * 50_000},
    }
    content = _call(
        monkeypatch,
        "orgmemory_complete_work_step",
        {"work_id": "work_0", "step_id": "s3", "output": {"evidence": "PR 7"}},
        packet,
        scope="write",
    )
    body = json.loads(content[0].text)

    assert len(content[0].text) < 1_000
    assert (body["id"], body["status"], body["worker"]) == ("work_0", "in_review", "GPT")
    assert body["steps"] == [
        {
            "id": "s3",
            "step_type": "worker_execution",
            "title": "Execute assigned work",
            "status": "completed",
        }
    ]
