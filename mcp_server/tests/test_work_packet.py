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


def _call(monkeypatch, arguments):
    monkeypatch.setattr(
        server, "get_access_token", lambda: SimpleNamespace(token="t", scopes=["read"])
    )
    seen = {}

    def request(method, url, **kwargs):
        seen["method"] = method
        seen["url"] = url
        return httpx.Response(200, json=PACKET, request=httpx.Request(method, url))

    monkeypatch.setattr(server.httpx, "request", request)
    result = asyncio.run(server.mcp.call_tool("orgmemory_get_work", arguments))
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
