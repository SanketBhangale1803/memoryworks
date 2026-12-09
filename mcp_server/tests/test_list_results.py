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


def _call(monkeypatch, name, arguments, payload):
    monkeypatch.setattr(
        server, "get_access_token", lambda: SimpleNamespace(token="t", scopes=["read"])
    )

    def request(method, url, **kwargs):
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


def test_other_list_tools_return_one_object(monkeypatch):
    content = _call(
        monkeypatch, "orgmemory_search_memories", {"project_id": "prj_x"}, [{"id": 1}, {"id": 2}]
    )

    assert len(content) == 1
    assert json.loads(content[0].text) == {"items": [{"id": 1}, {"id": 2}], "count": 2}
