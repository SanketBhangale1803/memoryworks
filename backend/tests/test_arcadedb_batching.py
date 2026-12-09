"""ArcadeDB writes are batched, edge lookups are indexed, edge listing is scoped.

Measured on ArcadeDB 26.5.1 with 120k existing edges: a 75-chunk document took
8.5 s and 309 requests to ingest, and an answer spent ~9 s listing edges. With
batching and the edge_key index the same document takes 0.5 s and 11 requests,
and listing walks out from the project's indexed vertices.
"""

from __future__ import annotations

import math
from typing import Any

import pytest

from app.graph.arcadedb_store import ArcadeDBGraphStore
from app.graph.migrations import (
    ACTIVATION_VECTOR_DIMENSIONS,
    CHUNK_VECTOR_INDEX,
    VERTEX_TYPES,
    schema_commands,
)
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

        def query(self, command: str) -> list:
            return []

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


def test_activation_schema_indexes_vectors_and_exact_terms():
    commands = schema_commands()
    assert CHUNK_VECTOR_INDEX in commands
    assert any("KnowledgeItem (centroid) LSM_VECTOR" in command for command in commands)
    assert any(
        "KnowledgeItem (project_id, search_terms BY ITEM)" in command for command in commands
    )
    assert any(
        "KnowledgeChunk (project_id, activation_terms BY ITEM)" in command for command in commands
    )


def test_activation_counts_source_idf_and_rescores_vector_term_and_window_matches():
    class ActivationClient(FakeClient):
        def query(self, command, params=None, language="sql"):
            self.queries.append((command, params, language))
            if "count(*)" in command:
                return [{"n": {"before": 8, "payments-service": 1}.get(params.get("term"), 10)}]
            if "vectorNeighbors" in command:
                return [{"id": "semantic-item"}]
            assert params["vector_ids"] == ["semantic-item"]
            assert params["vector_weight"] == 0.33
            assert params["window_boost"] == 0.15
            before, payment = math.log(1 + 10 / 9), math.log(1 + 10 / 2)
            assert params["weight0"] == pytest.approx(before / (before + payment))
            assert params["weight1"] == pytest.approx(payment / (before + payment))
            return [{"id": "outside-window", "score": params["weight1"]}]

    client = ActivationClient()
    result = ArcadeDBGraphStore(client).activate_sources(
        "p",
        [1.0, 0.0],
        ["Before", "payments-service", "before"],
        windows=["incident.active"],
        limit=3,
        vector_weight=0.33,
    )

    assert result[0][0] == "outside-window"
    assert all(params["project_id"] == "p" for _, params, _ in client.queries)
    vector_query, vector_params, _ = client.queries[3]
    assert "KnowledgeItem[centroid]" in vector_query and "filter: (SELECT @rid" in vector_query
    assert vector_params["limit"] == 3 and vector_params["dimensions"] == 2
    assert len(vector_params["query_vector"]) == ACTIVATION_VECTOR_DIMENSIONS
    query = client.queries[-1][0]
    assert "OR context_windows CONTAINSANY :windows" in query
    assert "THEN :window_boost ELSE 0.0 END" in query
    assert "vectorCosineSimilarity(:query_vector, centroid)" in query
    assert "ORDER BY score DESC LIMIT :limit" in query


def test_neighbours_follow_scoped_edges_and_thread_key_without_loading_vertices():
    client = FakeClient(
        {
            "PR_TOUCHES_FILE": [{"id": "pr-item"}],
            "thread_key IN": [{"id": "thread-reply"}],
            ".in('CHUNK_REFERENCES_SERVICE')": [{"id": "service-file"}],
        }
    )

    result = ArcadeDBGraphStore(client).neighbour_items("p", ["original"], limit=3)

    assert result == ["pr-item", "thread-reply", "service-file"]
    assert len(client.queries) == 4
    assert "FILE_IMPORTS_FILE" in client.queries[0][0]
    assert "FILE_IMPORTS_MODULE" in client.queries[2][0]
    assert all(
        "project_id=:project_id" in sql and params["project_id"] == "p"
        for sql, params, _ in client.queries
    )
    assert client.queries[3][1]["excluded"] == ["original", "pr-item", "thread-reply"]
    assert client.queries[3][1]["limit"] == 1


def test_chunks_for_items_and_nearest_chunks_project_the_original_embeddings():
    client = FakeClient(
        {
            "item_id IN": [{"id": "leaf", "item_id": "item", "embedding": "[1.0, 0.0]"}],
            "KnowledgeChunk[embedding]": [
                {"id": "recall", "item_id": "other", "distance": 0.0, "embedding": "[1.0, 0.0]"}
            ],
        }
    )
    store = ArcadeDBGraphStore(client)

    assert store.chunks_for_items("p", []) == []
    assert store.chunks_for_items("p", ["item"]) == [
        {"id": "leaf", "item_id": "item", "embedding": [1.0, 0.0]}
    ]
    assert store.nearest_chunks("p", [1.0, 0.0], limit=1) == [
        {"id": "recall", "item_id": "other", "embedding": [1.0, 0.0]}
    ]
    (items, vector) = client.queries
    assert "WHERE item_id IN :item_ids AND project_id=:project_id" in items[0]
    assert items[1]["item_ids"] == ["item"]
    assert "filter: (SELECT @rid FROM KnowledgeChunk WHERE project_id=:project_id" in vector[0]
    assert vector[1]["limit"] == 1 and vector[1]["dimensions"] == 2


def test_term_statistics_counts_project_chunks_and_exact_terms():
    class TermClient(FakeClient):
        def query(self, command, params=None, language="sql"):
            super().query(command, params, language)
            return [{"n": {"payments-service": 3, "unknown": 0}.get(params.get("term"), 12)}]

    client = TermClient()
    assert ArcadeDBGraphStore(client).term_statistics(
        "p", ["Payments-Service", "payments-service", "unknown"]
    ) == (12, {"payments-service": 3, "unknown": 0})
    assert len(client.queries) == 3
    assert all(
        sql.startswith("SELECT count(*)") and params["project_id"] == "p"
        for sql, params, _ in client.queries
    )
    assert "activation_terms CONTAINS :term" in client.queries[1][0]
    assert '"payments\\-service"' in client.queries[1][1]["legacy_term"]


def test_chunk_batch_marks_item_dirty_atomically_and_refreshes_its_centroid_once():
    client = FakeClient(
        {
            "WHERE item_id=:item_id": [
                {
                    "embedding": "[1.0, 0.0]",
                    "search_terms": '["before"]',
                    "context_window": "project_memory",
                },
                {
                    "embedding": "[0.0, 1.0]",
                    "search_terms": '["payments-service"]',
                    "context_window": "incident.active",
                },
            ]
        }
    )
    store = ArcadeDBGraphStore(client)
    with store.batch():
        for chunk_id in ("a", "b"):
            store.upsert_chunk(
                {
                    "id": chunk_id,
                    "item_id": "i",
                    "project_id": "p",
                    "embedding": [1.0, 0.0],
                    "search_terms": ["Before", "payments-service"],
                    "context_window": "incident.active",
                }
            )
    (script, params, language), (refresh, summary, _) = client.commands
    assert language == "sqlscript"
    assert script.count("UPDATE KnowledgeChunk") == 2
    assert script.count("UPDATE KnowledgeItem SET activation_revision=") == 1
    assert script.index("UPDATE KnowledgeItem") < script.index("COMMIT RETRY")
    assert params["s0_embedding_dimensions"] == 2
    assert params["s0_original_embedding"] == "[1.0, 0.0]"
    assert params["s0_activation_terms"] == ["before", "payments-service"]
    assert summary["s0_centroid"][:2] == [0.5, 0.5]
    assert summary["s0_terms"] == ["before", "payments-service"]
    assert summary["s0_windows"] == ["incident.active", "project_memory"]
    assert summary["s0_revision"] == params["s2_revision"]
    assert "AND activation_revision=:s0_revision" in refresh
    assert client.queries[0][1]["item_id"] == "i"


def test_activation_backfill_pages_legacy_chunks_and_items_before_creating_summaries(monkeypatch):
    monkeypatch.setattr(ArcadeDBGraphStore, "ACTIVATION_BACKFILL_BATCH", 1)

    class LegacyClient(FakeClient):
        def query(self, command, params=None, language="sql"):
            super().query(command, params, language)
            if "cursor" not in params or params["cursor"]:
                return []
            if "FROM KnowledgeChunk" in command:
                return [
                    {
                        "id": "c",
                        "project_id": "p",
                        "embedding": "[1.0, 0.0]",
                        "search_terms": '["Needle"]',
                    }
                ]
            return [
                {
                    "id": "i",
                    "project_id": "p",
                    "source_type": "slack",
                    "metadata_json": '{"channel_id":"channel","thread_ts":"root"}',
                }
            ]

    client = LegacyClient()
    assert ArcadeDBGraphStore(client).backfill_activation() == 1

    pages = [(sql, params) for sql, params, _ in client.queries if "cursor" in params]
    assert [params["cursor"] for _, params in pages] == ["", "c", "", "i"]
    assert all(params["limit"] == 1 and "ORDER BY id LIMIT :limit" in sql for sql, params in pages)
    assert "activation_chunk_count IS NULL" in client.queries[2][0]
    assert "text" not in client.queries[0][0]
    convert, index, summarize = client.commands
    assert convert[1]["s0_activation_terms"] == ["needle"]
    assert index[0] == CHUNK_VECTOR_INDEX
    assert summarize[1]["s0_thread_key"] == "p:channel:root"
    assert "UPDATE KnowledgeItem SET centroid" in summarize[0]
