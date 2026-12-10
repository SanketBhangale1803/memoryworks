"""orgmemory_ask stays inside an agent context window unless full detail is asked for."""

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
EVIDENCE_COUNT = 20
MEMORY_COUNT = 40

EVIDENCE = [
    {
        "chunk_id": f"chunk_{index:02d}",
        "source_type": "repo_file",
        "source_title": f"backend/app/services/payments/worker_{index:02d}.py",
        "source_url": (
            "https://github.com/acme/payments/blob/main/backend/app/services/"
            f"payments/worker_{index:02d}.py#L120-L240"
        ),
        "source_id": f"file:{PROJECT_ID}:backend/app/services/payments/worker_{index:02d}.py",
        "snippet": (
            "The payments worker retries failed reservations three times with jitter. " * 8
        )[:420],
        "exact_chunk": (
            "The payments worker retries failed reservations three times with jitter. " * 40
        )[:1900],
        "confidence": 0.81,
        "relevance": 0.81,
        "semantic_similarity": 0.77,
        "rerank_score": 0.9,
        "structural_relevance": 0.4,
        "reranker_model": "bge-reranker-v2",
    }
    for index in range(EVIDENCE_COUNT)
]

MEMORY_UNITS = [
    {
        "id": f"mem_{index:032d}",
        "project_id": PROJECT_ID,
        "type": "decision",
        "subject": f"payments worker {index}",
        "content": (
            f"Decision {index}: the payments worker retries failed reservations three "
            "times with jitter, and the Platform team owns the retry budget for every "
            "consumer in the fleet."
        ),
        "source_ids": [EVIDENCE[index % EVIDENCE_COUNT]["source_id"] for _ in range(4)],
        "confidence": 0.88,
        "valid_from": "2026-11-01T00:00:00+00:00",
        "status": "current",
    }
    for index in range(MEMORY_COUNT)
]

TRACE = {
    "query": "Prepare a release readiness brief for the payments worker",
    "route": {"domain": "payments", "subdomain": "release", "confidence": 0.9},
    "steps": [
        {
            "lane": f"lane_{index}",
            "candidates": index * 3,
            "kept": index,
            "reason": "selected source-backed evidence for the requested outcome " * 34,
            "detail": {"windows": ["w" * 400] * 8},
        }
        for index in range(10)
    ],
}

ANSWER = {
    "answer": "The payments worker retries failed reservations three times with jitter. " * 20,
    "answer_sufficient": True,
    "likely_cause": "Retry fan-out with a shared budget. " * 10,
    "confidence": 0.81,
    "trust_score": {
        "score": 0.81,
        "level": "high",
        "reason": "Three source-backed decisions agree. " * 8,
        "factors": {"source_count": 3, "recency": 0.9, "agreement": 0.8},
        "contradictions": [],
    },
    "related_services": [f"payments-worker-{index}" for index in range(20)],
    "related_files": [
        f"backend/app/services/payments/worker_{index:02d}.py" for index in range(20)
    ],
    "related_issues": [],
    "related_pull_requests": [],
    "related_slack_messages": [],
    "evidence": EVIDENCE,
    "retrieval_trace": TRACE,
    "suggested_runbooks": [],
    "safe_actions": ["Read the retry budget config before changing it."],
    "approval_required": [],
    "answer_kind": "plan",
    "answer_scope": "project",
    "searched_sources": 19,
    "diagnostic": False,
    "model": {"provider": "openai", "name": "gpt-5"},
    "memory_profile_used": f"project:{PROJECT_ID}",
    "memory_units": MEMORY_UNITS,
    "related_entities": [f"payments-worker-{index}" for index in range(20)],
    "updates": [
        {
            "from_id": f"mem_{index:032d}",
            "to_id": f"mem_{index + 1:032d}",
            "relationship": "UPDATES",
            "reason": "The newer decision narrows the retry budget for the fleet. " * 6,
        }
        for index in range(20)
    ],
    "conflicts": [
        {
            "from_id": f"mem_{index:032d}",
            "to_id": f"mem_{index + 2:032d}",
            "relationship": "CONTRADICTS",
            "reason": "One source says three retries, another says five. " * 6,
        }
        for index in range(20)
    ],
    "context_envelope": {
        "id": "ctx_1",
        "compiled_context": {"text": "compiled context " * 1000},
    },
}


def _bytes(payload) -> int:
    return len(json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8"))


def _call(monkeypatch, arguments):
    monkeypatch.setattr(
        server, "get_access_token", lambda: SimpleNamespace(token="t", scopes=["read"])
    )
    seen = {}

    def request(method, url, **kwargs):
        seen["method"] = method
        seen["url"] = url
        seen["json"] = kwargs["json"]
        return httpx.Response(200, json=ANSWER, request=httpx.Request(method, url))

    monkeypatch.setattr(server.httpx, "request", request)
    result = asyncio.run(server.mcp.call_tool("orgmemory_ask", arguments))
    content = result[0] if isinstance(result, tuple) else result
    return content, seen


def test_ask_defaults_to_a_compact_packet(monkeypatch):
    content, seen = _call(monkeypatch, {"project_id": PROJECT_ID, "query": "what retries?"})

    assert seen["json"] == {"project_id": PROJECT_ID, "query": "@orgmemory what retries?"}
    assert len(content) == 1
    assert len(content[0].text.encode("utf-8")) <= 16 * 1024
    answer = json.loads(content[0].text)
    assert _bytes(answer) <= 16 * 1024
    assert answer["answer"] == ANSWER["answer"]
    assert answer["answer_sufficient"] is True
    assert answer["confidence"] == 0.81
    assert answer["trust_score"] == {"level": "high"}
    assert "retrieval_trace" not in answer
    assert "exact_chunk" not in json.dumps(answer)


def test_ask_compact_keeps_every_citation_openable(monkeypatch):
    content, _ = _call(monkeypatch, {"project_id": PROJECT_ID, "query": "what retries?"})
    answer = json.loads(content[0].text)

    assert answer["evidence_count"] == EVIDENCE_COUNT
    assert len(answer["evidence"]) == EVIDENCE_COUNT
    for kept, original in zip(answer["evidence"], EVIDENCE, strict=True):
        assert kept["source_title"] == original["source_title"]
        assert kept["source_url"] == original["source_url"]
        assert kept["source_id"] == original["source_id"]
        assert kept["score"] == original["relevance"]
        assert len(kept["snippet"]) <= 400
        assert kept["snippet"]
    assert answer["memory_units_count"] == MEMORY_COUNT
    assert answer["memory_units_dropped"] == MEMORY_COUNT - 15
    assert len(answer["memory_units"]) == 15
    for unit in answer["memory_units"]:
        assert set(unit) == {"id", "type", "content", "confidence"}
        assert len(unit["content"]) <= 300


def test_ask_full_detail_passes_the_response_through(monkeypatch):
    content, seen = _call(
        monkeypatch, {"project_id": PROJECT_ID, "query": "what retries?", "detail": "full"}
    )

    assert seen["json"] == {"project_id": PROJECT_ID, "query": "@orgmemory what retries?"}
    assert len(content) == 1
    assert json.loads(content[0].text) == ANSWER
    assert _bytes(ANSWER) > 170 * 1024


def test_ask_rejects_an_unknown_detail_without_calling_the_api(monkeypatch):
    monkeypatch.setattr(
        server.httpx,
        "request",
        lambda *args, **kwargs: pytest.fail("the API should not be called"),
    )

    with pytest.raises(ValueError, match="detail"):
        server.orgmemory_ask(PROJECT_ID, "what retries?", detail="raw")
