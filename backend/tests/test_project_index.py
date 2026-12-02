"""Answers rank from a per-project index built once, not reloaded per question.

Measured on ArcadeDB 26.5.1 with 6,000 chunks across three repositories: a
workspace question made ~600 requests and moved 350-430 MB; with the index,
later questions make 3 requests and move none. Production's largest repository
held 48,084 chunks, reloaded 10-15 times per question.
"""

from __future__ import annotations

import json
import time
from typing import Any

from app.core.database import connect, utcnow
from app.graph.arcadedb_store import ArcadeDBGraphStore
from app.graph.graph_ranker import _tokens
from app.graph.project_index import GRAPH_ITEMS_PER_CHUNK, ProjectIndexCache, project_indexes
from app.graph.traversal import find_traversal_hits


def _chunk(chunk_id: str, text: str) -> dict[str, Any]:
    return {
        "id": chunk_id,
        "text": text,
        "source_type": "doc",
        "source_title": chunk_id,
        "embedding": "[]",
    }


def _add_item(project_id: str, item_id: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO projects (id,name,repository,status,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
            (project_id, project_id, "", "active", utcnow(), utcnow()),
        )
        conn.execute(
            "INSERT INTO knowledge_items (id,project_id,source_type,source_id,source_title,"
            "source_url,content,metadata_json,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (item_id, project_id, "doc", item_id, item_id, "", "x", "{}", utcnow()),
        )


def test_a_project_is_loaded_once_until_it_changes(graph):
    cache = ProjectIndexCache(max_chunks=1000)
    _add_item("prj_a", "item_1")
    loads: list[int] = []

    def load() -> list[dict[str, Any]]:
        loads.append(1)
        return [_chunk(f"c{len(loads)}", "retry policy for the webhook sender")]

    first = cache.get("prj_a", load, _tokens)
    assert cache.get("prj_a", load, _tokens) is first
    assert len(loads) == 1

    # An import (here: a new knowledge item) changes the project. The next
    # question is answered from the previous index while the new one builds.
    _add_item("prj_a", "item_2")
    assert cache.get("prj_a", load, _tokens) is first
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and cache.get("prj_a", load, _tokens) is first:
        time.sleep(0.02)
    rebuilt = cache.get("prj_a", load, _tokens)
    assert rebuilt is not first and rebuilt.records[0]["id"] == "c2"


def test_the_least_recently_used_projects_leave_first(graph):
    cache = ProjectIndexCache(max_chunks=3)
    for name in ("prj_x", "prj_y", "prj_z"):
        _add_item(name, f"item_{name}")
        cache.get(name, lambda: [_chunk("a", "one"), _chunk("b", "two")], _tokens)
    # 2 chunks each with room for 3: only the newest project fits
    assert list(cache._entries) == ["prj_z"]


def test_an_unchanged_project_is_never_rebuilt(graph, monkeypatch):
    """A timed rebuild of an unchanged project held two copies of the largest
    repository at once and ran the API out of memory (2026-12-02)."""
    cache = ProjectIndexCache(max_chunks=1000)
    _add_item("prj_still", "item_1")
    loads: list[int] = []

    def load() -> list[dict[str, Any]]:
        loads.append(1)
        return [_chunk("c1", "deploy freeze on fridays")]

    first = cache.get("prj_still", load, _tokens)
    later = time.monotonic() + 24 * 3600
    monkeypatch.setattr(time, "monotonic", lambda: later)
    assert cache.get("prj_still", load, _tokens) is first
    assert len(loads) == 1


def test_a_built_traversal_graph_counts_against_the_cap(graph):
    cache = ProjectIndexCache(max_chunks=10)
    for name in ("prj_g1", "prj_g2"):
        _add_item(name, f"item_{name}")
        cache.get(name, lambda: [_chunk("a", "one"), _chunk("b", "two")], _tokens)
    assert list(cache._entries) == ["prj_g1", "prj_g2"]

    # prj_g2 builds a graph worth 10 chunks: 12 chunk-equivalents with its own
    # chunks, so the least recently used project leaves.
    prepared = cache._entries["prj_g2"].chunks
    prepared.graph = ([{}] * (10 * GRAPH_ITEMS_PER_CHUNK), [])
    cache.rebalance()

    assert list(cache._entries) == ["prj_g2"]


def test_chunks_are_loaded_in_pages_past_arcadedbs_row_cap(monkeypatch):
    class PagedClient:
        def __init__(self, total: int) -> None:
            self.total = total
            self.calls: list[dict[str, Any]] = []

        def query(self, command: str, params: dict[str, Any] | None = None, language: str = "sql"):
            params = params or {}
            if "count(*)" in command:
                return [{"n": self.total}]
            self.calls.append(params)
            start, size = params["skip"], params["limit"]
            return [_chunk(f"c{i}", "x") for i in range(start, min(self.total, start + size))]

    monkeypatch.setattr(ArcadeDBGraphStore, "CHUNK_PAGE", 4)
    client = PagedClient(total=10)
    records = ArcadeDBGraphStore(client)._load_chunks("prj")

    assert [record["id"] for record in records] == [f"c{i}" for i in range(10)]
    assert [call["skip"] for call in client.calls] == [0, 4, 8]


def test_arcade_traverse_context_builds_lean_graph_and_scopes_queries(graph):
    project_id = "prj_lean_traversal"
    _add_item(project_id, "item_1")
    project_indexes.invalidate(project_id)

    chunk_record = {
        "id": "chunk_1",
        "text": "Settlement retries use exponential backoff in the payments worker.",
        "source_type": "repo_file",
        "source_title": "src/payments.py",
        "source_url": "https://example.invalid/payments.py",
        "service_names": json.dumps(["payments_service"]),
        "metadata_json": json.dumps({"source_id": "file:src/payments.py"}),
        "search_terms": json.dumps(["settlement", "payments"]),
        "embedding": "[]",
        "embedding_model": "",
        "embedding_version": 0,
        "content_hash": "hash1",
        "context_window": "payments",
        "domain": "backend",
        "subdomain": "billing",
    }

    class TraversalFakeClient:
        def __init__(self) -> None:
            self.queries: list[tuple[str, dict[str, Any]]] = []

        def query(self, command: str, params: dict[str, Any] | None = None, language: str = "sql"):
            params = dict(params or {})
            self.queries.append((command, params))
            if "FROM KnowledgeChunk WHERE project_id" in command and "SKIP :skip" in command:
                return [chunk_record] if params.get("skip", 0) == 0 else []
            if "expand(out('FILE_WRITTEN_IN_LANGUAGE'))" in command:
                return [{"id": "language:python", "name": "Python"}]
            if "expand(outE())" in command:
                if "FROM Service " in command:
                    return [
                        {
                            "rid": "#10:1",
                            "relationship": "SERVICE_DEFINED_IN_FILE",
                            "from_id": f"{project_id}:payments_service",
                            "to_id": f"{project_id}:src/payments.py",
                        }
                    ]
                if "FROM File " in command:
                    return [
                        {
                            "rid": "#10:2",
                            "relationship": "FILE_HAS_CHUNK",
                            "from_id": f"{project_id}:src/payments.py",
                            "to_id": "chunk_1",
                        },
                        {
                            "rid": "#10:3",
                            "relationship": "FILE_WRITTEN_IN_LANGUAGE",
                            "from_id": f"{project_id}:src/payments.py",
                            "to_id": "language:python",
                        },
                        {
                            "rid": "#10:4",
                            "relationship": "RUNBOOK_USES_SOURCE",
                            "from_id": f"{project_id}:src/payments.py",
                            "to_id": "item_1",
                        },
                    ]
                return []
            if "FROM Service WHERE project_id" in command:
                return [{"id": f"{project_id}:payments_service", "name": "payments_service"}]
            if "FROM File WHERE project_id" in command:
                return [
                    {
                        "id": f"{project_id}:src/payments.py",
                        "path": "src/payments.py",
                        "filename": "payments.py",
                    }
                ]
            if "FROM KnowledgeItem WHERE project_id" in command:
                return [{"id": "item_1"}]
            return []

    client = TraversalFakeClient()
    store = ArcadeDBGraphStore(client)
    try:
        evidence = store.traverse_context(
            project_id, "How does payments_service handle retries?", max_hops=2
        )
        assert [item.chunk_id for item in evidence] == ["chunk_1"]
        assert evidence[0].text == chunk_record["text"]
        assert evidence[0].metadata["graph_hops"] == 2
        assert [e["relationship"] for e in evidence[0].metadata["graph_path_edges"]] == [
            "SERVICE_DEFINED_IN_FILE",
            "FILE_HAS_CHUNK",
        ]

        # Language is scoped through File; Dependency is skipped with no Package nodes.
        assert not any("FROM Language " in sql for sql, _ in client.queries)
        assert not any("FROM Dependency " in sql for sql, _ in client.queries)
        assert not any("PACKAGE_HAS_DEPENDENCY" in sql for sql, _ in client.queries)
        assert any("FILE_WRITTEN_IN_LANGUAGE" in sql for sql, _ in client.queries)

        # KnowledgeItem only projects id (never raw content).
        item_node_queries = [
            sql
            for sql, _ in client.queries
            if "FROM KnowledgeItem " in sql and "expand(" not in sql
        ]
        assert item_node_queries == [
            "SELECT id FROM KnowledgeItem WHERE project_id=:project_id LIMIT :limit"
        ]

        # Edge listing only runs outE() on the 4 active vertex types.
        edge_queries = [sql for sql, _ in client.queries if "expand(" in sql and "outE()" in sql]
        assert len(edge_queries) == 4
        assert not any("bothE()" in sql for sql, _ in client.queries)

        # Prepared graph holds compact tuples only (no chunk dicts/text, no non-traversal edges).
        prepared = project_indexes._entries[project_id].chunks
        assert prepared.graph is not None
        nodes, edges = prepared.graph
        assert all(isinstance(node, tuple) and len(node) == 3 for node in nodes)
        assert all(node[1] != "KnowledgeChunk" for node in nodes)
        assert all(isinstance(edge, tuple) and len(edge) == 3 for edge in edges)
        assert [edge[2] for edge in edges] == [
            "SERVICE_DEFINED_IN_FILE",
            "FILE_HAS_CHUNK",
            "FILE_WRITTEN_IN_LANGUAGE",
        ]
        assert (
            prepared.weight
            == len(prepared.records) + (len(nodes) + len(edges)) // GRAPH_ITEMS_PER_CHUNK
        )

        # Cached graph serves subsequent queries with zero ArcadeDB queries.
        query_count = len(client.queries)
        repeat = store.traverse_context(project_id, "payments_service retries", max_hops=2)
        assert [item.chunk_id for item in repeat] == ["chunk_1"]
        assert len(client.queries) == query_count
    finally:
        project_indexes.invalidate(project_id)


def test_find_traversal_hits_matches_identically_for_dicts_and_compact_tuples():
    dict_nodes = [
        {"id": "svc:api", "node_type": "Service", "name": "payments_service"},
        {"id": "file:1", "node_type": "File", "path": "src/payments.py", "filename": "payments.py"},
        {"id": "chunk:1", "node_type": "KnowledgeChunk", "text": "irrelevant"},
    ]
    dict_edges = [
        {
            "from_id": "svc:api",
            "to_id": "file:1",
            "relationship": "SERVICE_DEFINED_IN_FILE",
        },
        {
            "from_id": "file:1",
            "to_id": "chunk:1",
            "relationship": "FILE_HAS_CHUNK",
        },
    ]
    tuple_nodes = [
        ("svc:api", "Service", "svc:api payments_service"),
        ("file:1", "File", "file:1 src/payments.py payments.py"),
    ]
    tuple_edges = [
        ("svc:api", "file:1", "SERVICE_DEFINED_IN_FILE"),
        ("file:1", "chunk:1", "FILE_HAS_CHUNK"),
    ]

    hits_from_dicts = find_traversal_hits(
        dict_nodes, dict_edges, "How does payments_service work?", max_hops=3, limit=12
    )
    hits_from_tuples = find_traversal_hits(
        tuple_nodes,
        tuple_edges,
        "How does payments_service work?",
        max_hops=3,
        limit=12,
        chunk_ids={"chunk:1"},
    )

    assert hits_from_tuples == hits_from_dicts


class _CountingClient:
    """An ArcadeDB stand-in that reports a chunk count and records every query."""

    def __init__(self, total: int) -> None:
        self.total = total
        self.queries: list[str] = []

    def query(self, command: str, params: dict[str, Any] | None = None, language: str = "sql"):
        self.queries.append(command)
        if "count(*)" in command:
            return [{"n": self.total}]
        return []


def test_a_project_too_large_for_memory_is_never_loaded(graph, monkeypatch):
    """48,084 chunks in one repository needed ~1.4 GB and ran the API out of
    memory (2026-12-02). Over the per-project cap, no page is read at all."""
    import pytest

    from app.core.config import settings
    from app.graph.project_index import ProjectTooLargeToIndex

    monkeypatch.setattr(settings, "graph_index_max_project_chunks", 100)
    client = _CountingClient(total=101)

    store = ArcadeDBGraphStore(client)
    with pytest.raises(ProjectTooLargeToIndex):
        store._load_chunks("prj_huge")
    assert not [query for query in client.queries if "count(*)" not in query]

    # Until the project changes, the next question does not count again.
    with pytest.raises(ProjectTooLargeToIndex):
        store._load_chunks("prj_huge")
    assert len(client.queries) == 1


def test_warming_skips_a_project_too_large_for_memory(graph, monkeypatch):
    from app.core.config import settings

    _add_item("prj_warm_huge", "item_1")
    project_indexes.invalidate("prj_warm_huge")
    monkeypatch.setattr(settings, "graph_index_max_project_chunks", 100)
    store = ArcadeDBGraphStore(_CountingClient(total=500))

    assert store.warm_indexes() == 0  # skipped, not raised
    assert "prj_warm_huge" not in project_indexes._entries


def test_the_swarm_reports_a_project_too_large_to_search():
    from app.graph.project_index import ProjectTooLargeToIndex
    from app.swarm.service import ContextActivationSwarm

    def too_large():
        raise ProjectTooLargeToIndex("prj_huge", 48_084, 25_000)

    swarm = ContextActivationSwarm.__new__(ContextActivationSwarm)
    report = swarm._run_agent("prj_huge", None, ("sensory_activation", "role", too_large))

    assert report.status == "too_large"
    assert "48,084" in (report.error or "")
