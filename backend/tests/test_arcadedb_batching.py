"""ArcadeDB writes are batched, edge lookups are indexed, edge listing is scoped.

Measured on ArcadeDB 26.5.1 with 120k existing edges: a 75-chunk document took
8.5 s and 309 requests to ingest, and an answer spent ~9 s listing edges. With
batching and the edge_key index the same document takes 0.5 s and 11 requests,
and listing walks out from the project's indexed vertices.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.graph.arcadedb_store import ArcadeDBGraphStore
from app.graph.migrations import VERTEX_TYPES, schema_commands
from app.graph.schema import EDGE_TYPES, PROJECT_SCOPED_VERTEX_TYPES


class FakeClient:
    def __init__(self, query_results: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.commands: list[tuple[str, dict[str, Any], str]] = []
        self.queries: list[tuple[str, dict[str, Any], str]] = []
        self.query_results = query_results or {}

    def command(self, command: str, params: dict[str, Any] | None = None, language: str = "sql"):
        self.commands.append((command, dict(params or {}), language))
        return []

    def query(self, command: str, params: dict[str, Any] | None = None, language: str = "sql"):
        self.queries.append((command, dict(params or {}), language))
        for marker, result in self.query_results.items():
            if marker in command:
                return result
        return []


def test_writes_outside_a_batch_are_sent_at_once():
    client = FakeClient()
    store = ArcadeDBGraphStore(client)
    store.upsert_chunk({"id": "c1", "project_id": "p", "text": "x"})
    assert len(client.commands) == 1
    assert client.commands[0][0].startswith("UPDATE KnowledgeChunk")


def test_a_batch_sends_one_transaction_with_renamed_parameters():
    client = FakeClient()
    store = ArcadeDBGraphStore(client)
    with store.batch():
        store.upsert_chunk({"id": "c1", "project_id": "p", "text": "first"})
        store.upsert_chunk({"id": "c2", "project_id": "p", "text": "second"})
        store.link("CHUNK_DERIVED_FROM", "KnowledgeChunk", "c1", "KnowledgeItem", "i1")
        assert client.commands == []

    assert len(client.commands) == 1
    script, params, language = client.commands[0]
    assert language == "sqlscript"
    assert script.startswith("BEGIN;") and script.rstrip().endswith("COMMIT RETRY 5;")
    # Each statement's parameters are its own, so two chunks never collide.
    assert params["s0_id"] == "c1" and params["s1_id"] == "c2"
    assert params["s0_text"] == "first" and params["s1_text"] == "second"
    assert ":s1_text" in script and ":text" not in script
    assert params["s2_edge_key"] == "CHUNK_DERIVED_FROM:c1:i1"


def test_a_batch_writes_each_edge_once():
    client = FakeClient()
    store = ArcadeDBGraphStore(client)
    with store.batch():
        for _ in range(5):
            store.link("PROJECT_HAS_SERVICE", "Project", "p", "Service", "p:api")
    script = client.commands[0][0]
    assert script.count("CREATE EDGE PROJECT_HAS_SERVICE") == 1


def test_a_large_batch_commits_in_pieces(monkeypatch):
    monkeypatch.setattr(ArcadeDBGraphStore, "BATCH_SIZE", 3)
    client = FakeClient()
    store = ArcadeDBGraphStore(client)
    with store.batch():
        for index in range(7):
            store.upsert_chunk({"id": f"c{index}", "project_id": "p"})
    assert len(client.commands) == 3  # 3 + 3 + 1


def test_buffered_writes_are_still_sent_when_the_block_fails():
    client = FakeClient()
    store = ArcadeDBGraphStore(client)
    with pytest.raises(RuntimeError), store.batch():
        store.upsert_chunk({"id": "c1", "project_id": "p"})
        raise RuntimeError("extraction failed")
    assert len(client.commands) == 1


def test_a_nested_batch_joins_the_outer_one():
    client = FakeClient()
    store = ArcadeDBGraphStore(client)
    with store.batch():
        store.upsert_chunk({"id": "c1", "project_id": "p"})
        with store.batch():
            store.upsert_chunk({"id": "c2", "project_id": "p"})
        assert client.commands == []
    assert len(client.commands) == 1


def test_edge_listing_walks_out_from_indexed_vertices_and_dedupes():
    edge = {"rid": "#40:1", "relationship": "CHUNK_DERIVED_FROM", "from_id": "c1", "to_id": "i1"}
    client = FakeClient(
        {
            "FROM KnowledgeChunk WHERE project_id": [edge],
            # The same edge, reached again from the item at its other end.
            "FROM KnowledgeItem WHERE project_id": [edge],
        }
    )
    store = ArcadeDBGraphStore(client)
    edges = store.list_edges("p", limit=100)
    assert edges == [{"relationship": "CHUNK_DERIVED_FROM", "from_id": "c1", "to_id": "i1"}]
    assert store.list_edges("p", "NOT_AN_EDGE") == []


def test_every_edge_type_gets_an_edge_key_index():
    commands = schema_commands()
    for edge_type in EDGE_TYPES:
        assert f"CREATE INDEX IF NOT EXISTS ON {edge_type} (edge_key) NOTUNIQUE" in commands
    for vertex_type in VERTEX_TYPES:
        assert f"CREATE INDEX IF NOT EXISTS ON {vertex_type} (id) UNIQUE" in commands
    for vertex_type in PROJECT_SCOPED_VERTEX_TYPES:
        assert f"CREATE INDEX IF NOT EXISTS ON {vertex_type} (project_id) NOTUNIQUE" in commands
    assert "CREATE INDEX IF NOT EXISTS ON KnowledgeChunk (item_id) NOTUNIQUE" in commands
    assert "CREATE INDEX IF NOT EXISTS ON KnowledgeItem (source_id) NOTUNIQUE" in commands


def test_list_edges_walks_out_edges_once():
    service_edge = {
        "rid": "#50:1",
        "relationship": "SERVICE_DEPENDS_ON_SERVICE",
        "from_id": "p:api",
        "to_id": "p:db",
    }
    repo_edge = {
        "rid": "#51:1",
        "relationship": "ORG_HAS_REPO",
        "from_id": "org:1",
        "to_id": "repo:p",
    }
    client = FakeClient({"FROM Service WHERE project_id": [service_edge]})
    store = ArcadeDBGraphStore(client)

    deps = store.list_edges("p", "SERVICE_DEPENDS_ON_SERVICE", limit=50)
    assert deps == [
        {"relationship": "SERVICE_DEPENDS_ON_SERVICE", "from_id": "p:api", "to_id": "p:db"}
    ]
    assert all("outE('SERVICE_DEPENDS_ON_SERVICE')" in q[0] for q in client.queries)
    assert client.queries[0][1]["limit"] == 50

    client = FakeClient({"FROM Repository WHERE project_id": [repo_edge]})
    store = ArcadeDBGraphStore(client)
    org_repos = store.list_edges("p", "ORG_HAS_REPO", limit=25)
    assert org_repos == [{"relationship": "ORG_HAS_REPO", "from_id": "org:1", "to_id": "repo:p"}]
    repo_queries = [q for q in client.queries if "FROM Repository " in q[0]]
    assert repo_queries and all("inE('ORG_HAS_REPO')" in q[0] for q in repo_queries)

    client.queries.clear()
    store.list_edges("p", limit=100)
    non_repo_queries = [q for q in client.queries if "FROM Repository " not in q[0]]
    assert all("outE()" in q[0] and "bothE()" not in q[0] for q in non_repo_queries)
    assert all(q[1]["limit"] <= 100 for q in non_repo_queries)


def test_initialize_ignores_existing_schema_errors():
    class ExistingSchemaClient:
        def __init__(self) -> None:
            self.calls = 0

        def ensure_database(self) -> None:
            return None

        def command(
            self, command: str, params: dict[str, Any] | None = None, language: str = "sql"
        ):
            self.calls += 1
            if "CREATE PROPERTY" in command:
                raise RuntimeError("Property already defined")
            if "CREATE INDEX" in command:
                raise RuntimeError("Index already exists")
            return []

    client = ExistingSchemaClient()
    ArcadeDBGraphStore(client).initialize()
    assert client.calls == len(schema_commands())

    class FailingClient(ExistingSchemaClient):
        def command(
            self, command: str, params: dict[str, Any] | None = None, language: str = "sql"
        ):
            raise RuntimeError("disk full")

    with pytest.raises(RuntimeError, match="disk full"):
        ArcadeDBGraphStore(FailingClient()).initialize()


def test_stale_chunks_are_filtered_in_the_database_without_embeddings():
    """Listing every chunk (embeddings included) to check four fields had the
    worker killed for memory on each start with a 48k-chunk repository."""
    client = FakeClient({"FROM KnowledgeChunk": [{"id": "c1", "text": "old"}]})
    stale = ArcadeDBGraphStore(client).stale_chunks("prj", "bge-small", 1)

    assert stale == [{"id": "c1", "text": "old"}]
    ((sql, params, _),) = client.queries
    assert "embedding," not in sql and "SELECT FROM" not in sql
    assert "embedding_model<>:model" in sql and "embedding_version<>:version" in sql
    assert params["model"] == "bge-small" and params["version"] == 1


def test_the_startup_backfill_upgrades_only_stale_chunks(graph):
    from app.audit import AuditService
    from app.hcag_adapter import HCAGAdapter
    from app.ingestion import IngestionService

    hcag = HCAGAdapter(graph)
    ingestion = IngestionService(graph, hcag, AuditService())
    project_id = ingestion.create_project("Backfill")
    ingestion.ingest_item(project_id, "doc", "Notes", "Deploys freeze on Fridays.")
    current = graph.list_nodes(project_id, "KnowledgeChunk", 100)
    assert current and hcag.backfill_existing_chunks()["chunks_upgraded"] == 0

    legacy = dict(current[0], content_hash="", embedding_model="old-model")
    graph.upsert_chunk(legacy)
    assert hcag.backfill_existing_chunks()["chunks_upgraded"] == 1
    assert hcag.backfill_existing_chunks()["chunks_upgraded"] == 0
