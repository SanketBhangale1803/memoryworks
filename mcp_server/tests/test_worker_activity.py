"""orgmemory_worker_activity stays inside the same context budget as orgmemory_ask."""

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

PROJECT_ID = "prj_f11ab0522b5345daafb6"
ITEM_COUNT = 20
LONG = "Readable docstring facts and extraction tests passed. " * 60


def _work_item(index: int) -> dict:
    return {
        "kind": "work",
        "id": f"work_{index:02d}",
        "project_id": PROJECT_ID,
        "objective": f"[DeepSeek] Objective {index}. {LONG}",
        "status": "in_review" if index % 4 == 0 else "completed",
        "worker": "DeepSeek V4.1 Flash",
        "workers": ["DeepSeek V4.1 Flash", "DeepSeek"],
        "created_at": f"2026-12-10T09:{index:02d}:00Z",
        "updated_at": f"2026-12-10T10:{index:02d}:00Z",
        "latest_event": {
            "summary": f"Latest event {index}. {LONG}",
            "event_type": "assigned",
            "created_at": f"2026-12-10T10:{index:02d}:00Z",
        },
    }


def _outcome_item(index: int) -> dict:
    return {
        "kind": "outcome",
        "id": f"out_{index:02d}",
        "project_id": PROJECT_ID,
        "task": f"[DeepSeek] Task {index}. {LONG}",
        "action": "Readable docstring facts",
        "outcome": "succeeded" if index % 3 else "failed",
        "reason": f"Reason {index}. {LONG}",
        "target": f"https://github.com/acme/memoryworks/pull/{index}",
        "actor": "DeepSeek V4.1 Flash",
        "workers": ["DeepSeek V4.1 Flash", "DeepSeek"],
        "observed_at": f"2026-12-10T11:{index:02d}:00Z",
    }


ITEMS = [
    _work_item(index) if index % 2 == 0 else _outcome_item(index) for index in range(ITEM_COUNT)
]

FEED = {
    "project_id": PROJECT_ID,
    "worker": "DeepSeek V4.1 Flash",
    "since": "",
    "limit": 20,
    "offset": 0,
    "count": ITEM_COUNT,
    "total": 240,
    "has_more": True,
    "workers": [
        {
            "worker": "DeepSeek",
            "succeeded": 7,
            "partial": 2,
            "failed": 1,
            "open_work": 5,
            "work_items": 10,
            "outcomes": 10,
        },
        {
            "worker": "DeepSeek V4.1 Flash",
            "succeeded": 7,
            "partial": 2,
            "failed": 1,
            "open_work": 5,
            "work_items": 10,
            "outcomes": 10,
        },
    ],
    "items": ITEMS,
}


def _bytes(payload) -> int:
    return len(json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8"))


def _call(monkeypatch, arguments, payload=None):
    monkeypatch.setattr(
        server, "get_access_token", lambda: SimpleNamespace(token="t", scopes=["read"])
    )
    seen = {}

    def request(method, url, **kwargs):
        seen["method"] = method
        seen["url"] = url
        return httpx.Response(200, json=payload or FEED, request=httpx.Request(method, url))

    monkeypatch.setattr(server.httpx, "request", request)
    result = asyncio.run(server.mcp.call_tool("orgmemory_worker_activity", arguments))
    content = result[0] if isinstance(result, tuple) else result
    return content, seen


def test_worker_activity_defaults_to_a_compact_page(monkeypatch):
    content, seen = _call(
        monkeypatch,
        {"project_id": PROJECT_ID, "worker": "DeepSeek V4.1 Flash"},
    )

    assert seen["method"] == "GET"
    assert seen["url"].endswith(
        f"/api/work/activity?limit=20&project_id={PROJECT_ID}" "&worker=DeepSeek%20V4.1%20Flash"
    )
    assert len(content) == 1
    assert len(content[0].text.encode("utf-8")) <= 16 * 1024
    compact = json.loads(content[0].text)
    assert _bytes(compact) <= 16 * 1024
    assert compact["total"] == 240
    assert compact["has_more"] is True
    assert compact["count"] == ITEM_COUNT
    assert compact["items_dropped"] == 0
    assert len(compact["items"]) == ITEM_COUNT
    for kept, original in zip(compact["items"], ITEMS, strict=True):
        assert kept["kind"] == original["kind"]
        assert kept["id"] == original["id"]
        assert kept["workers"] == original["workers"]
        if original["kind"] == "work":
            assert kept["status"] == original["status"]
            assert kept["worker"] == original["worker"]
            assert len(kept["objective"]) <= 400
            assert len(kept["latest_event"]) <= 400
        else:
            assert kept["outcome"] == original["outcome"]
            assert kept["target"] == original["target"]
            assert len(kept["task"]) <= 400
            assert len(kept["reason"]) <= 400
    assert (
        "Readable docstring facts and extraction tests passed." in compact["items"][0]["objective"]
    )


def test_worker_activity_compact_keeps_the_worker_counts(monkeypatch):
    content, _ = _call(monkeypatch, {"project_id": PROJECT_ID})
    compact = json.loads(content[0].text)

    assert compact["workers"] == [
        {
            "worker": "DeepSeek",
            "succeeded": 7,
            "partial": 2,
            "failed": 1,
            "open_work": 5,
        },
        {
            "worker": "DeepSeek V4.1 Flash",
            "succeeded": 7,
            "partial": 2,
            "failed": 1,
            "open_work": 5,
        },
    ]


def test_worker_activity_full_detail_passes_the_response_through(monkeypatch):
    content, seen = _call(
        monkeypatch,
        {"project_id": PROJECT_ID, "detail": "full"},
    )

    assert seen["url"].endswith(f"/api/work/activity?limit=20&project_id={PROJECT_ID}")
    assert len(content) == 1
    assert json.loads(content[0].text) == FEED
    assert _bytes(FEED) > 16 * 1024


def test_worker_activity_rejects_an_unknown_detail_without_calling_the_api(monkeypatch):
    monkeypatch.setattr(
        server.httpx,
        "request",
        lambda *args, **kwargs: pytest.fail("the API should not be called"),
    )

    with pytest.raises(ValueError, match="detail"):
        server.orgmemory_worker_activity(PROJECT_ID, detail="raw")


def test_worker_activity_drops_the_oldest_items_only_when_text_cannot_shrink():
    items = [
        {
            "kind": "work",
            "id": f"work_{index:03d}",
            "project_id": PROJECT_ID,
            "objective": "x",
            "status": "assigned",
            "worker": "W" * 600,
            "workers": ["W" * 600],
            "updated_at": "2026-12-10T10:00:00Z",
            "latest_event": None,
        }
        for index in range(200)
    ]
    result = {
        "project_id": PROJECT_ID,
        "worker": "",
        "since": "",
        "limit": 200,
        "offset": 0,
        "count": 200,
        "total": 200,
        "has_more": False,
        "workers": [
            {"worker": "W" * 600, "succeeded": 0, "partial": 0, "failed": 0, "open_work": 200}
        ],
        "items": items,
    }

    compact = server._compact_worker_activity(result)

    assert compact["items_dropped"] > 0
    assert compact["count"] == len(compact["items"])
    assert compact["has_more"] is True
    assert [item["id"] for item in compact["items"]] == [
        item["id"] for item in items[: len(compact["items"])]
    ]
