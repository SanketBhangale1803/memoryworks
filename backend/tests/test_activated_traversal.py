from __future__ import annotations

import logging
import re
from threading import Lock
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.graph import activated_traversal, activation, arcadedb_store
from app.graph.arcadedb_store import ArcadeDBGraphStore


class FakeClient:
    def __init__(self, nodes, edges):
        self.nodes = nodes
        self.edges = edges
        self.frontiers = []
        self.seed_queries = []
        self.hit_queries = []

    def query(self, sql, params):
        assert params["project_id"] == "p"
        scoped = {rid: node for rid, node in self.nodes.items() if node[2] == "p"}
        if sql.startswith("SELECT @rid AS rid"):
            kind = re.search(r"FROM \(SELECT FROM (\w+) WHERE id IN :ids\)", sql)[1]
            assert kind in {"KnowledgeItem", "KnowledgeChunk"}
            assert "WHERE project_id=:project_id LIMIT :limit" in sql
            self.seed_queries.append((kind, params["ids"]))
            rows = [
                {"rid": rid, "id": node_id, "node_type": node_type}
                for rid, (node_id, node_type, _) in scoped.items()
                if node_type == kind and node_id in params["ids"]
            ]
        elif "expand(bothE(" in sql:
            assert "@out.project_id=:project_id" in sql
            assert "@in.project_id=:project_id" in sql
            assert "CHUNK_REFERENCES_SERVICE" in sql and "RUNBOOK_HAS_STEP" not in sql
            assert "text" not in sql
            frontier = set(re.search(r"FROM \[([^]]+)\]", sql)[1].split(","))
            self.frontiers.append(frontier)
            rows = [
                {
                    "from_rid": start,
                    "from_id": scoped[start][0],
                    "from_type": scoped[start][1],
                    "to_rid": end,
                    "to_id": scoped[end][0],
                    "to_type": scoped[end][1],
                    "relationship": relationship,
                }
                for start, end, relationship in self.edges
                if (start in frontier or end in frontier)
                and start in scoped
                and end in scoped
                and f"'{relationship}'" in sql
            ]
        else:
            assert sql.startswith("SELECT id,text,")
            assert "FROM (SELECT FROM KnowledgeChunk WHERE id IN :ids)" in sql
            assert "WHERE project_id=:project_id LIMIT :limit" in sql
            assert "embedding" not in sql
            self.hit_queries.append(params["ids"])
            rows = [
                {"id": node_id, "text": f"Evidence from {node_id}", "source_type": "incident"}
                for node_id, kind, _ in scoped.values()
                if kind == "KnowledgeChunk" and node_id in params["ids"]
            ]
        return rows[: params["limit"]]


def _activated_store(monkeypatch, client, *, items=(), neighbours=(), chunks=()):
    monkeypatch.setattr(settings, "hcag_activation", "on")
    monkeypatch.setattr(activated_traversal, "project_version", lambda _: (1, "now"))
    monkeypatch.setattr(arcadedb_store, "_removed_items", lambda _: set())
    store = ArcadeDBGraphStore(client)
    calls = []

    def activate(graph, project_id, query, *, project_version):
        assert graph is store
        calls.append((project_id, query, project_version))
        return [{"id": chunk_id} for chunk_id in chunks], SimpleNamespace(
            sources=[(item_id, 1.0) for item_id in items], neighbours=neighbours
        )

    monkeypatch.setattr(activation, "activate", activate)
    for method in ("_prepared", "_load_traversal_nodes", "_list_edges", "list_nodes", "list_edges"):
        monkeypatch.setattr(store, method, lambda *args, **kwargs: pytest.fail("full graph load"))
    return store, calls


@pytest.mark.parametrize("max_hops", [1, 2])
def test_activated_item_reaches_incident_in_two_hops(monkeypatch, max_hops):
    client = FakeClient(
        nodes={
            "#1:0": ("source", "KnowledgeItem", "p"),
            "#1:1": ("neighbour", "KnowledgeItem", "p"),
            "#2:0": ("activated", "KnowledgeChunk", "p"),
            "#2:1": ("incident", "KnowledgeChunk", "p"),
            "#2:2": ("outside", "KnowledgeChunk", "q"),
            "#2:3": ("ignored", "KnowledgeChunk", "p"),
            "#3:0": ("billing", "Service", "p"),
        },
        edges=[
            ("#1:0", "#3:0", "MENTIONS"),
            ("#2:1", "#3:0", "CHUNK_REFERENCES_SERVICE"),
            ("#2:2", "#3:0", "CHUNK_REFERENCES_SERVICE"),
            ("#2:3", "#3:0", "RUNBOOK_HAS_STEP"),
        ],
    )
    store, calls = _activated_store(
        monkeypatch, client, items=["source"], neighbours=["neighbour"], chunks=["activated"]
    )

    evidence = store.traverse_context("p", "Payment retries", max_hops=max_hops)

    assert calls == [("p", "Payment retries", "(1, 'now')")]
    assert client.seed_queries == [
        ("KnowledgeItem", ["source", "neighbour"]),
        ("KnowledgeChunk", ["activated"]),
    ]
    assert client.frontiers == [{"#1:0", "#1:1", "#2:0"}, {"#3:0"}][:max_hops]
    if max_hops == 1:
        assert evidence == [] and client.hit_queries == []
        return
    assert client.hit_queries == [["incident"]]
    (incident,) = evidence
    assert incident.text == "Evidence from incident"
    assert incident.metadata["graph_seed_id"] == "source"
    assert incident.metadata["graph_seed_type"] == "KnowledgeItem"
    assert incident.metadata["graph_hops"] == 2
    assert [edge["direction"] for edge in incident.metadata["graph_path_edges"]] == [
        "forward",
        "reverse",
    ]


def test_recall_chunks_can_seed_traversal_and_hops_are_capped(monkeypatch):
    client = FakeClient(
        nodes={
            "#1:0": ("recall", "KnowledgeChunk", "p"),
            "#1:1": ("incident", "KnowledgeChunk", "p"),
            "#3:0": ("first", "Service", "p"),
            "#3:1": ("second", "Service", "p"),
            "#3:2": ("third", "Service", "p"),
        },
        edges=[
            ("#1:0", "#3:0", "CHUNK_REFERENCES_SERVICE"),
            ("#3:0", "#3:1", "SERVICE_DEPENDS_ON_SERVICE"),
            ("#3:1", "#3:2", "SERVICE_DEPENDS_ON_SERVICE"),
            ("#3:2", "#1:1", "CHUNK_REFERENCES_SERVICE"),
        ],
    )
    store, _ = _activated_store(monkeypatch, client, chunks=["recall"])

    assert store.traverse_context("p", "Billing retries", max_hops=8) == []
    assert client.frontiers == [{"#1:0"}, {"#3:0"}, {"#3:1"}]
    assert client.hit_queries == []

    client.edges[-1] = ("#3:1", "#1:1", "CHUNK_REFERENCES_SERVICE")
    (incident,) = store.traverse_context("p", "Billing retries", max_hops=8)
    assert incident.metadata["graph_seed_type"] == "KnowledgeChunk"
    assert incident.metadata["graph_hops"] == 3


def test_caps_frontier_and_total_vertices(monkeypatch, caplog):
    services = {f"#2:{i}": (f"service_{i}", "Service", "p") for i in range(205)}
    chunks = {f"#3:{i}": (f"incident_{i}", "KnowledgeChunk", "p") for i in range(2_200)}
    client = FakeClient(
        nodes={"#1:0": ("source", "KnowledgeItem", "p"), **services, **chunks},
        edges=[("#1:0", rid, "MENTIONS") for rid in services]
        + [(f"#2:{i // 11}", rid, "CHUNK_REFERENCES_SERVICE") for i, rid in enumerate(chunks)],
    )
    store, _ = _activated_store(monkeypatch, client, items=["source"])
    caplog.set_level(logging.INFO, logger=activated_traversal.__name__)

    evidence = store.traverse_context("p", "Payment retries", limit=2_000)

    assert [len(frontier) for frontier in client.frontiers] == [1, 200]
    assert len(evidence) == 2_000 - 1 - len(services)
    assert len(client.hit_queries) == 1
    assert "frontier capped for project p at 200 before hop 2" in caplog.text
    assert "nodes capped for project p at 2000" in caplog.text


def test_caps_seed_frontier_and_keeps_later_seed_paths(monkeypatch, caplog):
    items = {f"#1:{i}": (f"item_{i}", "KnowledgeItem", "p") for i in range(205)}
    client = FakeClient(
        nodes={**items, "#2:0": ("incident", "KnowledgeChunk", "p")},
        edges=[("#1:150", "#2:0", "CHUNK_DERIVED_FROM")],
    )
    store, _ = _activated_store(monkeypatch, client, items=[item[0] for item in items.values()])
    caplog.set_level(logging.INFO, logger=activated_traversal.__name__)

    (incident,) = store.traverse_context("p", "Payment retries")

    assert len(client.seed_queries[0][1]) == 200
    assert len(client.frontiers[0]) == 200
    assert incident.metadata["graph_seed_id"] == "item_150"
    assert "seed frontier capped for project p at 200" in caplog.text


def test_empty_activation_skips_traversal_queries(monkeypatch):
    client = FakeClient(nodes={}, edges=[])
    store, _ = _activated_store(monkeypatch, client)

    assert store.traverse_context("p", "Payment retries") == []
    assert not (client.seed_queries or client.frontiers or client.hit_queries)


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_off_and_shadow_use_existing_prepared_graph(monkeypatch, mode):
    monkeypatch.setattr(settings, "hcag_activation", mode)
    monkeypatch.setattr(
        activation, "activate", lambda *args, **kwargs: pytest.fail("activated traversal")
    )
    store = ArcadeDBGraphStore(FakeClient(nodes={}, edges=[]))
    calls = []
    prepared = SimpleNamespace(
        graph_lock=Lock(),
        graph=(
            [("service", "Service", "payments")],
            [("incident", "service", "CHUNK_REFERENCES_SERVICE")],
        ),
        records=[{"id": "incident", "text": "Payment retries are bounded."}],
    )

    def load(project_id):
        calls.append(project_id)
        return prepared

    monkeypatch.setattr(store, "_prepared", load)
    (hit,) = store.traverse_context("p", "payments retries")

    assert calls == ["p"]
    assert hit.chunk_id == "incident" and hit.text == "Payment retries are bounded."
    assert hit.metadata["graph_seed_id"] == "service"
