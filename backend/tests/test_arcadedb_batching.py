"""ArcadeDB writes are batched, edge lookups are indexed, edge listing is scoped.

Measured on ArcadeDB 26.5.1 with 120k existing edges: a 75-chunk document took
8.5 s and 309 requests to ingest, and an answer spent ~9 s listing edges. With
batching and the edge_key index the same document takes 0.5 s and 11 requests,
and listing walks out from the project's indexed vertices.
"""

from __future__ import annotations

import math
import re
from typing import Any

import pytest

from app.core import activity
from app.graph import arcadedb_store
from app.graph.arcade_client import ArcadeDBError
from app.graph.arcadedb_store import ArcadeDBGraphStore
from app.graph.migrations import (
    VERTEX_TYPES,
    schema_commands,
    vector_index_command,
)
from app.graph.schema import EDGE_TYPES, PROJECT_SCOPED_VERTEX_TYPES
from app.retrieval import semantic


class FakeClient:
    def __init__(self, query_results: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.commands: list[tuple[str, dict[str, Any], str]] = []
        self.queries: list[tuple[str, dict[str, Any], str]] = []
        self.query_results = query_results or {}

    def ensure_database(self) -> None:
        pass

    def command(self, command: str, params: dict[str, Any] | None = None, language: str = "sql"):
        self.commands.append((command, dict(params or {}), language))
        return []

    def query(self, command: str, params: dict[str, Any] | None = None, language: str = "sql"):
        self.queries.append((command, dict(params or {}), language))
        for marker, result in self.query_results.items():
            if marker in command:
                return result
        return []


def _activation_store(client: FakeClient) -> ArcadeDBGraphStore:
    store = ArcadeDBGraphStore(client)
    store._activation_dimensions = 2
    return store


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


def test_initialize_ignores_existing_schema_errors(monkeypatch):
    monkeypatch.setattr(ArcadeDBGraphStore, "_provider_dimensions", 2)

    class ExistingSchemaClient:
        def __init__(self) -> None:
            self.calls = 0

        def ensure_database(self) -> None:
            return None

        def query(self, command: str, params=None) -> list:
            if "schema:indexes" in command:
                return [{"name": name} for name in params["names"]]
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


def test_activation_schema_indexes_provider_width_and_exact_terms(monkeypatch):
    queries = []

    class Provider:
        def embed_query(self, text):
            queries.append(text)
            return [1.0] * 384

    monkeypatch.setattr(semantic, "get_semantic_provider", Provider)
    client = FakeClient()
    store = ArcadeDBGraphStore(client)
    store.initialize()
    store.initialize()

    assert len(queries) == 1
    vector_ddl = [command for command, _, _ in client.commands if "LSM_VECTOR" in command]
    assert set(vector_ddl) == {
        vector_index_command("KnowledgeChunk", "embedding", 384),
        vector_index_command("KnowledgeItem", "centroid", 384),
    }
    commands = schema_commands()
    assert any(
        "KnowledgeItem (project_id, search_terms BY ITEM)" in command for command in commands
    )
    assert any(
        "KnowledgeChunk (project_id, activation_terms BY ITEM)" in command for command in commands
    )


@pytest.mark.parametrize("index_name", ["KnowledgeChunk[embedding]", "KnowledgeItem[centroid]"])
def test_mismatched_index_disables_activation_without_rebuilding(monkeypatch, caplog, index_name):
    monkeypatch.setattr(ArcadeDBGraphStore, "_provider_dimensions", 384)

    class MismatchedIndex(FakeClient):
        def query(self, command, params=None, language="sql"):
            super().query(command, params, language)
            if "schema:indexes" in command:
                return [{"name": index_name}]
            assert params["probe_vector"] == [0.0] * 384
            raise ArcadeDBError("Query vector dimension 384 does not match index dimension 96")

    client = MismatchedIndex()
    store = ArcadeDBGraphStore(client)
    store.initialize()

    assert index_name in caplog.text and "width 96" in caplog.text and "width 384" in caplog.text
    assert store.backfill_activation() == 0
    with pytest.raises(RuntimeError, match="activation is unavailable"):
        store.nearest_chunks("p", [1.0] * 384)
    assert all("LSM_VECTOR" not in command for command, _, _ in client.commands)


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
    result = _activation_store(client).activate_sources(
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
    assert vector_params["query_vector"] == [1.0, 0.0]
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


def test_chunks_for_items_and_nearest_chunks_preserve_embeddings():
    client = FakeClient(
        {
            "item_id IN": [{"id": "leaf", "item_id": "item", "embedding": "[1.0, 0.0]"}],
            "KnowledgeChunk[embedding]": [
                {"id": "recall", "item_id": "other", "distance": 0.0, "embedding": "[1.0, 0.0]"}
            ],
        }
    )
    store = _activation_store(client)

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
    assert store.nearest_chunks("p", [1.0]) == []
    assert len(client.queries) == 2


def test_writes_keep_one_native_copy_of_vectors_with_other_widths():
    client = FakeClient()
    store = _activation_store(client)
    store.upsert_chunk({"id": "other", "project_id": "p", "embedding": [0.5, 1.0, 0.0]})

    ((_, params, _),) = client.commands
    assert params["embedding"] is None
    assert params["unindexed_embedding"] == [0.5, 1.0, 0.0]
    assert params["embedding_dimensions"] == 3
    assert params["embedding_has_norm"] is False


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
    assert "MATCHES" not in client.queries[1][0]
    assert client.queries[1][1] == {"project_id": "p", "term": "payments-service"}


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
    store = _activation_store(client)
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
    assert params["s0_embedding"] == [1.0, 0.0]
    assert params["s0_unindexed_embedding"] is None
    assert params["s0_activation_terms"] == ["before", "payments-service"]
    assert summary["s0_centroid"] == [0.5, 0.5]
    assert summary["s0_terms"] == ["before", "payments-service"]
    assert summary["s0_windows"] == ["incident.active", "project_memory"]
    assert summary["s0_revision"] == params["s2_revision"]
    assert "AND activation_revision=:s0_revision" in refresh
    assert client.queries[0][1]["item_id"] == "i"


def test_activation_backfill_yields_logs_and_resumes_pending_pages(monkeypatch, caplog):
    assert ArcadeDBGraphStore.ACTIVATION_BACKFILL_BATCH == 25
    monkeypatch.setattr(ArcadeDBGraphStore, "ACTIVATION_BACKFILL_BATCH", 1)
    events = []
    pauses = []
    monkeypatch.setattr(activity, "wait_for_answers", lambda _: events.append("wait"))
    caplog.set_level("INFO", logger=arcadedb_store.__name__)

    def pause(seconds):
        assert events[-1] == "commit"
        assert 0 < seconds < 1
        events.append("sleep")
        pauses.append(seconds)
        if len(pauses) == 1:
            raise InterruptedError("worker stopped after committing a page")

    monkeypatch.setattr(arcadedb_store, "sleep", pause)

    rid_of = {"c1": 1, "c2": 2, "i": 1}

    class LegacyClient(FakeClient):
        pending_chunks = ["c1", "c2"]
        pending_items = ["i"]

        def query(self, command, params=None, language="sql"):
            super().query(command, params, language)
            listed = re.search(r"FROM \[(#\d+):(\d+)\]", command)
            chunks = "FROM KnowledgeChunk" in command or bool(listed and listed.group(1) == "#1")
            pending = self.pending_chunks if chunks else self.pending_items
            if "count(*)" in command:
                return [{"n": len(pending)}]
            if "ORDER BY @rid LIMIT :limit" in command or listed:
                assert (
                    "embedding_dimensions IS NULL" in command
                    if chunks
                    else "activation_chunk_count IS NULL" in command
                )
            if "ORDER BY @rid LIMIT :limit" in command:
                # The sorted page carries record ids only, never vectors.
                assert command.startswith("SELECT @rid AS rid FROM")
                assert events[-1] == "wait"
                events.append("page")
                assert params["limit"] == 1
                after = re.search(r"@rid>#\d+:(\d+) AND", command)
                ids = [id_ for id_ in pending if not after or rid_of[id_] > int(after.group(1))]
                prefix = "#1" if chunks else "#2"
                return [{"rid": f"{prefix}:{rid_of[ids[0]]}"}] if ids else []
            if not listed:
                return []
            ids = [id_ for id_ in pending if rid_of[id_] == int(listed.group(2))]
            if not ids:
                return []
            if chunks:
                return [
                    {
                        "rid": f"#1:{rid_of[ids[0]]}",
                        "id": ids[0],
                        "project_id": "p",
                        "embedding": "[1.0, 0.0]" if ids[0] == "c1" else "[0.0, 1.0, 0.0]",
                        "search_terms": '["Needle"]',
                    }
                ]
            return [
                {
                    "rid": "#2:1",
                    "id": "i",
                    "project_id": "p",
                    "source_type": "slack",
                    "metadata_json": '{"channel_id":"channel","thread_ts":"root"}',
                }
            ]

        def command(self, command, params=None, language="sql"):
            super().command(command, params, language)
            if "UPDATE KnowledgeChunk" in command:
                self.pending_chunks.remove(params["s0_id"])
                events.append("commit")
            if "UPDATE KnowledgeItem SET centroid" in command:
                self.pending_items.remove(params["s1_item_id"])
                events.append("commit")

    client = LegacyClient()
    store = _activation_store(client)
    with pytest.raises(InterruptedError):
        store.backfill_activation()
    assert client.pending_chunks == ["c2"]
    assert "KnowledgeChunk 1 / 2" in caplog.text
    assert events == ["wait", "page", "commit", "sleep"]

    assert store.backfill_activation() == 1
    assert not client.pending_chunks and not client.pending_items
    assert "KnowledgeChunk 1 / 1" in caplog.text and "KnowledgeItem 1 / 1" in caplog.text
    assert len(pauses) == 3
    convert, resume, index, summarize, *rebuilds = client.commands
    # A backfill that changed rows rebuilds the activation lookup indexes.
    assert [command[0] for command in rebuilds] == [
        f"REBUILD INDEX `{name}`" for name in arcadedb_store.ACTIVATION_LOOKUP_INDEXES
    ]
    assert convert[1]["s0_embedding"] == [1.0, 0.0]
    assert convert[1]["s0_activation_terms"] == ["needle"]
    assert resume[1]["s0_embedding"] is None
    assert resume[1]["s0_unindexed_embedding"] == [0.0, 1.0, 0.0]
    assert index[0] == vector_index_command("KnowledgeChunk", "embedding", 2)
    assert summarize[1]["s0_thread_key"] == "p:channel:root"


ITEM_LOOKUP = "SELECT @rid AS rid, id, project_id, source_id, source_type FROM KnowledgeItem"
SMALL_ITEM = {"rid": "#2:1", "id": "item_small", "project_id": "p", "source_id": "doc:small"}


def test_large_source_leaves_search_at_once_and_the_worker_frees_its_chunks(graph, monkeypatch):
    """Deleting one chunk costs ~0.25 s in ArcadeDB, so a request never deletes thousands."""
    monkeypatch.setattr(arcadedb_store, "sleep", lambda seconds: None)

    class DeleteClient(FakeClient):
        remaining = [f"#1:{n}" for n in range(150)]

        def query(self, command, params=None, language="sql"):
            super().query(command, params, language)
            if command.startswith(ITEM_LOOKUP):
                return [
                    {"rid": "#2:1", "id": "item_big", "project_id": "p", "source_id": "doc:big"}
                ]
            if "count(*)" in command:
                return [{"n": len(self.remaining)}]
            if command.startswith("SELECT @rid AS rid, project_id, item_id FROM KnowledgeChunk"):
                return [
                    {"rid": rid, "project_id": "p", "item_id": "item_big"}
                    for rid in self.remaining[: params["limit"]]
                ]
            return []

        def command(self, command, params=None, language="sql"):
            super().command(command, params, language)
            if command.startswith("DELETE FROM ["):
                gone = set(command[len("DELETE FROM [") : -1].split(","))
                self.remaining = [rid for rid in self.remaining if rid not in gone]
            return []

    client = DeleteClient()
    store = _activation_store(client)
    assert store.delete_source_knowledge("p", "doc:big", "doc") == 1

    sent = [command for command, _, _ in client.commands]
    assert not any(command.startswith("DELETE FROM KnowledgeChunk") for command in sent)
    assert "DELETE FROM [#2:1]" in sent
    assert not any(command.startswith("DELETE FROM KnowledgeItem") for command in sent)
    chunks = [{"id": "c1", "item_id": "item_big"}, {"id": "c2", "item_id": "item_kept"}]
    assert arcadedb_store._without_removed("p", chunks) == [chunks[1]]
    assert store.chunks_for_items("p", ["item_big"]) == []

    assert store.collect_removed_chunks() == 150
    assert not client.remaining
    batches = [
        command for command, _, _ in client.commands if command.startswith("DELETE FROM [#1:")
    ]
    assert len(batches) == 2
    assert arcadedb_store._removed_items("p") == set()
    assert store.collect_removed_chunks() == 0


def test_small_source_is_deleted_inline(graph):
    client = FakeClient(
        {
            ITEM_LOOKUP: [SMALL_ITEM],
            "count(*)": [{"n": 3}],
            "SELECT @rid AS rid, project_id, item_id": [
                {"rid": f"#1:{n}", "project_id": "p", "item_id": "item_small"} for n in range(3)
            ],
        }
    )
    store = _activation_store(client)
    store.delete_source_knowledge("p", "doc:small", "doc")

    sent = [command for command, _, _ in client.commands]
    assert "DELETE FROM [#1:0,#1:1,#1:2]" in sent
    assert arcadedb_store._removed_items("p") == set()


def test_chunk_delete_rebuilds_stale_indexes_and_retries(graph):
    """A stale boolean-key index made every chunk delete fail in production."""

    class StaleIndexClient(FakeClient):
        failed = False

        def command(self, command, params=None, language="sql"):
            if command.startswith("DELETE FROM [") and not self.failed:
                self.failed = True
                raise ArcadeDBError(
                    'ArcadeDB 500: {"exception":"java.lang.NegativeArraySizeException"}'
                )
            return super().command(command, params, language)

    client = StaleIndexClient(
        {
            ITEM_LOOKUP: [SMALL_ITEM],
            "count(*)": [{"n": 3}],
            "SELECT @rid AS rid, project_id, item_id": [
                {"rid": f"#1:{n}", "project_id": "p", "item_id": "item_small"} for n in range(3)
            ],
        }
    )
    store = _activation_store(client)
    store.delete_source_knowledge("p", "doc:small", "doc")

    sent = [command for command, _, _ in client.commands]
    rebuilds = [command for command in sent if command.startswith("REBUILD INDEX")]
    assert len(rebuilds) == len(arcadedb_store.ACTIVATION_LOOKUP_INDEXES)
    assert sent.index(rebuilds[-1]) < next(
        i for i, command in enumerate(sent) if command.startswith("DELETE FROM [")
    )


def test_unrelated_delete_errors_are_not_retried(graph):
    class BrokenClient(FakeClient):
        def command(self, command, params=None, language="sql"):
            if command.startswith("DELETE FROM ["):
                raise ArcadeDBError("ArcadeDB 500: syntax error")
            return super().command(command, params, language)

    client = BrokenClient(
        {
            ITEM_LOOKUP: [SMALL_ITEM],
            "count(*)": [{"n": 3}],
            "SELECT @rid AS rid, project_id, item_id": [
                {"rid": f"#1:{n}", "project_id": "p", "item_id": "item_small"} for n in range(3)
            ],
        }
    )
    with pytest.raises(ArcadeDBError):
        _activation_store(client).delete_source_knowledge("p", "doc:small", "doc")
    assert not any(command.startswith("REBUILD INDEX") for command, _, _ in client.commands)


def test_stale_index_never_leaks_or_deletes_another_projects_chunks(graph):
    """On 2026-12-11 a stale project_id index returned another project's chunks."""
    foreign = {"rid": "#1:9", "project_id": "other", "item_id": "item_small"}
    own = {"rid": "#1:1", "project_id": "p", "item_id": "item_small"}
    client = FakeClient(
        {
            ITEM_LOOKUP: [SMALL_ITEM],
            "count(*)": [{"n": 2}],
            "SELECT @rid AS rid, project_id, item_id": [own, foreign],
            "SELECT project_id FROM KnowledgeChunk": [{"project_id": "p"}, {"project_id": "other"}],
        }
    )
    store = _activation_store(client)
    store.delete_source_knowledge("p", "doc:small", "doc")

    sent = [command for command, _, _ in client.commands]
    assert "DELETE FROM [#1:1]" in sent
    assert not any("#1:9" in command for command in sent)
    assert arcadedb_store._in_project("p", [own, foreign]) == [own]

    # The next collection pass sees the drift and rebuilds the knowledge indexes.
    client.query_results["SELECT name FROM schema:indexes"] = [
        {"name": "KnowledgeChunk[project_id]"},
        {"name": "KnowledgeChunk_0_123"},
    ]
    store.collect_removed_chunks()
    assert "REBUILD INDEX `KnowledgeChunk[project_id]`" in [c for c, _, _ in client.commands]
    assert not any("KnowledgeChunk_0_123" in c for c, _, _ in client.commands)


def test_item_delete_checks_project_and_source_before_touching_chunks(graph):
    client = FakeClient(
        {
            ITEM_LOOKUP: [
                SMALL_ITEM,
                {**SMALL_ITEM, "rid": "#2:2", "id": "foreign", "project_id": "other"},
                {**SMALL_ITEM, "rid": "#2:3", "id": "unrelated", "source_id": "doc:other"},
                {"rid": "#2:4", "id": "missing", "source_id": "doc:small"},
            ],
            "count(*)": [{"n": 150}],
        }
    )
    store = _activation_store(client)
    assert store.delete_source_knowledge("p", "doc:small") == 1
    assert arcadedb_store._removed_items("p") == {"item_small"}
    assert [p["item_id"] for sql, p, _ in client.queries if "KnowledgeChunk" in sql] == [
        "item_small"
    ]
    sent = [sql for sql, _, _ in client.commands]
    assert sent == [
        "DELETE FROM [#2:1]",
        "DELETE FROM EvidenceSource WHERE project_id=:project_id AND id=:source_id",
    ]
    assert "p" in arcadedb_store._DRIFT_SUSPECTS


def test_item_delete_rejects_invalid_rid_before_writes():
    client = FakeClient({ITEM_LOOKUP: [SMALL_ITEM, {**SMALL_ITEM, "rid": "#2:3]"}]})
    with pytest.raises(ArcadeDBError, match="record id"):
        _activation_store(client).delete_source_knowledge("p", "doc:small")
    assert not client.commands
    assert len(client.queries) == 1


def test_bulk_item_delete_checks_each_page_and_repository_type():
    class PagedClient(FakeClient):
        def query(self, command, params=None, language="sql"):
            assert command.startswith(ITEM_LOOKUP)
            if "@rid>#2:2" in command:
                return [{**SMALL_ITEM, "rid": "#2:3", "source_type": "doc"}]
            return [
                {**SMALL_ITEM, "source_type": "repo_file"},
                {**SMALL_ITEM, "rid": "#2:2", "source_type": "repo_file", "project_id": "other"},
            ]

    client = PagedClient()
    store = _activation_store(client)
    store.BATCH_SIZE = 2
    store.clear_repository_knowledge("p")
    assert [sql for sql, _, _ in client.commands if sql.startswith("DELETE FROM [")] == [
        "DELETE FROM [#2:1]"
    ]
    assert not any("DELETE FROM KnowledgeItem" in sql for sql, _, _ in client.commands)
    client.commands.clear()
    assert store.delete_project_nodes("p", ["KnowledgeItem"]) == 2
    assert [sql for sql, _, _ in client.commands] == ["DELETE FROM [#2:1]", "DELETE FROM [#2:3]"]


def test_activation_on_never_builds_a_whole_project_index(monkeypatch):
    from app.graph import activation

    monkeypatch.setattr(arcadedb_store.settings, "hcag_activation", "on")
    calls = []

    def fake_retrieve(store, project_id, query, service_name=None, limit=12, **kwargs):
        calls.append((project_id, query, limit, kwargs["rerank"]))
        return ["activated"], None

    monkeypatch.setattr(activation, "retrieve", fake_retrieve)
    store = _activation_store(FakeClient())
    monkeypatch.setattr(
        store, "_prepared", lambda project_id: pytest.fail("loaded the whole project")
    )

    assert store.retrieve_context("p", "who owns billing", limit=7, rerank=False) == ["activated"]
    assert calls == [("p", "who owns billing", 7, False)]
    assert store.warm_indexes() == 0
    assert store.traverse_context("p", "who owns billing") == []
