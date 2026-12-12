"""Count records crossing the ArcadeDB boundary on a 60,000-chunk project."""

from __future__ import annotations

import json
import re
import time
from collections import Counter

import pytest

from app.api import routes
from app.api.schemas import BriefingRequest
from app.core.config import settings
from app.core.database import connect, init_db, rows
from app.graph import activation
from app.graph.arcadedb_store import ArcadeDBGraphStore
from app.graph.project_index import ProjectTooLargeToIndex
from app.hcag_adapter import HCAGAdapter
from app.ingestion import IngestionService
from app.memory import company as company_module
from app.memory.brain import CompanyBrainService
from app.memory.company import CompanyMemoryService
from app.retrieval import RetrievalService
from app.retrieval.semantic import get_semantic_provider
from app.swarm import ContextActivationSwarm

PROJECT = "sap-ai-prs-scale"
QUERY = "Why does ledger_service retry timed out requests?"
BODY = "ledger_service retries timed out requests three times to tolerate transient errors."
ITEMS = 400
CHUNKS_PER_ITEM = 150
ROW_BUDGET = 3_000


class ScaleClient:
    def __init__(self):
        embedding = get_semantic_provider().embed_query(QUERY)
        self.items = [f"item-{number}" for number in range(ITEMS)]
        self.chunks = {
            f"chunk-{index}": {
                "id": f"chunk-{index}",
                "project_id": PROJECT,
                "item_id": self.items[index // CHUNKS_PER_ITEM],
                "source_type": "incident",
                "source_title": "Ledger retry incident",
                "text": BODY,
                "service_names": ["ledger_service"],
                "metadata_json": json.dumps({"source_id": f"source-{index // CHUNKS_PER_ITEM}"}),
                "search_terms": ["ledger_service", "retry", "requests", "timed"],
                "embedding": embedding,
            }
            for index in range(ITEMS * CHUNKS_PER_ITEM)
        }
        self.reads = Counter()
        self.violations = []

    def command(self, sql, params=None, language="sql"):
        return []

    def query(self, sql, params=None, language="sql"):
        try:
            name, records = self._select(sql, params or {})
        except Exception:
            # The swarm catches a lane failure, so retain every invalid read for
            # the request-level assertion as well as failing the current lane.
            self.violations.append(sql)
            raise
        self.reads[name] += len(records)
        return records

    def _select(self, sql, params):
        assert params["project_id"] == PROJECT, sql
        if "count(*)" in sql:
            if " AS count" in sql:
                return "counts", [{"count": 0}]
            count = len(self.chunks) if "FROM KnowledgeChunk" in sql else len(self.items)
            return "counts", [{"n": count}]

        assert re.search(r"\bLIMIT (?::\w+|\$\w+|\d+)", sql), sql
        limit = params.get("limit", 0)
        if "vectorNeighbors" in sql:
            assert "LIMIT :scope_limit).@rid" in sql
            assert ":overfetch" in sql and "LIMIT :merged_limit" in sql
            assert params["merged_limit"] == 2 * limit
            if "KnowledgeItem[centroid]" in sql:
                return (
                    "source vector",
                    [{"id": item, "distance": 0.1} for item in self.items[:limit]] * 2,
                )
            assert "KnowledgeChunk[embedding]" in sql
            # Keep the recall lane outside the activated items so both paths
            # contribute, and include the duplicate rows seen by both probes.
            end = len(self.chunks)
            rows = [
                {**self.chunks[f"chunk-{index}"], "distance": 0.1}
                for index in range(end - limit, end)
            ]
            return "chunk vector", rows * 2

        if sql.startswith("SELECT id, project_id, (") and "ORDER BY score DESC" in sql:
            return "sources", [{"id": item, "score": 1.0} for item in self.items[:limit]]
        if sql.startswith("MATCH {type:KnowledgeItem") or "thread_key IN" in sql:
            return (
                "neighbours",
                [{"id": item} for item in self.items if item not in params["excluded"]][:limit],
            )

        if "WHERE item_id=:item0 LIMIT :per_item" in sql:
            assert sql.count("WHERE item_id=:") == sql.count("LIMIT :per_item) WHERE project_id=")
            per_item = params["per_item"]
            item_ids = [value for key, value in params.items() if re.fullmatch(r"item\d+", key)]
            assert limit == len(item_ids) * per_item
            return "leaves", [
                self.chunks[f"chunk-{start + offset}"]
                for item_id in item_ids
                for start in [int(item_id.split("-")[1]) * CHUNKS_PER_ITEM]
                for offset in range(min(per_item, CHUNKS_PER_ITEM))
            ]

        if sql.startswith("SELECT @rid AS rid"):
            kind = re.search(r"FROM \(SELECT FROM (Knowledge\w+) WHERE id IN :ids\)", sql)[1]
            bucket = 2 if kind == "KnowledgeItem" else 3
            return "vertices", [
                {"id": node_id, "rid": f"#{bucket}:{node_id.split('-')[1]}", "node_type": kind}
                for node_id in params["ids"][:limit]
            ]
        if "expand(bothE(" in sql:
            assert "@in.project_id=:project_id" in sql and "@out.project_id=:project_id" in sql
            frontier = re.search(r"FROM \[([^]]+)\]", sql)[1].split(",")
            assert len(frontier) <= 200
            return "edges", self._edges(frontier, limit)
        if sql.startswith("SELECT id,text,") and "WHERE id IN :ids)" in sql:
            return "evidence", [self.chunks[chunk_id] for chunk_id in params["ids"][:limit]]
        if sql.startswith("SELECT @out.id AS chunk_id"):
            assert "WHERE id IN :chunk_ids LIMIT :seed_limit" in sql
            assert limit <= 120
            return (
                "trace",
                [
                    {"chunk_id": chunk_id, "relationship": "MENTIONS", "target_id": f"service-{n}"}
                    for chunk_id in params["chunk_ids"]
                    if chunk_id in self.chunks
                    for n in range(120)
                ][:limit],
            )
        if sql.startswith("SELECT FROM ContextWindow "):
            return "windows", []
        raise AssertionError(f"Unexpected read: {sql}")

    @staticmethod
    def _edges(frontier, limit):
        if "#2:0" in frontier:
            start = ("#2:0", "item-0", "KnowledgeItem")
            ends = [(f"#4:{index}", f"service-{index}", "Service") for index in range(600)]
            relationship = "MENTIONS"
        elif "#4:0" in frontier:
            start = ("#4:0", "service-0", "Service")
            ends = [
                (f"#3:{index}", f"chunk-{index}", "KnowledgeChunk")
                for index in range(59_000, 59_600)
            ]
            relationship = "CHUNK_REFERENCES_SERVICE"
        else:
            return []
        return [
            {
                "from_rid": start[0],
                "from_id": start[1],
                "from_type": start[2],
                "to_rid": rid,
                "to_id": node_id,
                "to_type": kind,
                "relationship": relationship,
            }
            for rid, node_id, kind in ends[:limit]
        ]

    def assert_row_budget(self, operation):
        total = sum(self.reads.values())
        print(f"{operation}: {total} ArcadeDB rows ({dict(sorted(self.reads.items()))})")
        assert not self.violations
        assert total < ROW_BUDGET


@pytest.fixture
def scale_store(graph, monkeypatch):
    monkeypatch.setattr(settings, "hcag_activation", "on")
    monkeypatch.setattr(settings, "graph_index_max_project_chunks", 25_000)
    init_db()
    client = ScaleClient()
    store = ArcadeDBGraphStore(client)
    hcag = HCAGAdapter(store)
    store._activation_dimensions = len(hcag.embedding_provider.embed_query(QUERY))
    IngestionService(store, hcag).create_project("SAP-AI-PRs scale fixture", project_id=PROJECT)
    with connect() as conn:
        conn.executemany(
            """INSERT INTO knowledge_items
            (id,project_id,source_type,source_id,source_title,source_url,content,metadata_json,created_at)
            VALUES (?,?,'incident',?,'Ledger retry incident','',?,'{}','now')""",
            [(item, PROJECT, f"source-{index}", BODY) for index, item in enumerate(client.items)],
        )
    activation.hot_set().clear()
    yield store, hcag, client
    activation.hot_set().clear()


def test_ask_reads_under_budget_and_has_evidence(scale_store):
    _, hcag, client = scale_store

    result = RetrievalService(hcag).ask(PROJECT, QUERY, scope="project")

    assert result["evidence"]
    assert "too large to search yet" not in json.dumps(result)
    leaves = (activation.SOURCE_LIMIT + activation.NEIGHBOUR_LIMIT) * 8
    assert leaves <= client.reads["leaves"] <= 2 * leaves
    assert client.reads["edges"] > 0
    client.assert_row_budget("ask")


def test_long_objective_completes_all_lanes_within_budget(scale_store, monkeypatch):
    _, hcag, client = scale_store
    checks = "retry latency timeout ownership deployment incident rollback policy audit".split()
    tasks = [
        f"Review {checks[number % len(checks)]} for component{number} before release{number}."
        for number in range(49)
    ]
    objective = " ".join([*tasks, "Explain why ledger_service retries timed-out requests."])
    assert len(objective.split()) == 300
    route = hcag.route_query(PROJECT, objective, persist=False)
    original = client.query
    scored_terms = []

    def delayed_query(sql, params=None, language="sql"):
        time.sleep(0.04)
        if "ORDER BY score DESC" in sql:
            scored_terms.append(params["terms"])
        return original(sql, params, language)

    monkeypatch.setattr(client, "query", delayed_query)
    monkeypatch.setattr(
        "app.graph.graph_ranker.get_reranker",
        lambda: pytest.fail("long objective invoked the cross-encoder"),
    )
    reports = ContextActivationSwarm(hcag).collect_project(
        PROJECT, objective, route, allowed_team_ids=None, job_timeout_seconds=10
    )
    print([(r.agent, r.status, r.latency_ms) for r in reports], client.reads["counts"])
    assert {r.agent for r in reports} == {
        "sensory_activation",
        "graph_forager",
        "current_truth_historian",
    }
    assert all(r.status == "complete" and r.latency_ms < 10_000 for r in reports)
    assert all(r.candidates for r in reports if r.agent != "current_truth_historian")
    assert len(scored_terms) == 2
    assert all("ledger_service" in terms and len(terms) <= 16 for terms in scored_terms)
    assert client.reads["counts"] <= 3 * (1 + 16)
    client.assert_row_budget("long objective")


def test_project_briefing_reads_under_budget_and_cites_memory(scale_store, monkeypatch):
    store, _, client = scale_store
    principal = {"id": "test-owner", "role": "owner", "active_workspace_id": "test-workspace"}
    company = CompanyMemoryService(store)
    monkeypatch.setattr(routes, "_authenticate", lambda _: principal)
    monkeypatch.setattr(routes, "company_memory", company)
    with connect() as conn:
        conn.execute(
            "INSERT INTO workspaces VALUES ('test-workspace','Test workspace','test-workspace','now','now')"
        )
        conn.execute("INSERT INTO workspace_projects VALUES ('test-workspace',?)", (PROJECT,))
        conn.executemany(
            """INSERT INTO memory_units
            (id,project_id,type,subject,content,confidence,valid_from,created_at,updated_at)
            VALUES (?,?,'fact',?,'The reporting pipeline emits daily totals.',0.7,'now','now','now')""",
            [(f"scale-memory-{n}", PROJECT, f"Reporting pipeline {n}") for n in range(ITEMS)],
        )
    unit = company.create(
        PROJECT, "incident", "Ledger retry incident", BODY, [], 0.9, {"service": "ledger_service"}
    )
    sqlite_rows = 0

    def count_sqlite_rows(sql, params=()):
        nonlocal sqlite_rows
        result = rows(sql, params)
        sqlite_rows += len(result)
        return result

    monkeypatch.setattr(company_module, "rows", count_sqlite_rows)
    monkeypatch.setattr(routes, "rows", count_sqlite_rows)

    result = routes.create_briefing(
        BriefingRequest(task=QUERY, service="ledger_service", project_id=PROJECT)
    )

    assert result["failure_state"] == "none"
    assert unit["id"] in {item["memory_id"] for item in result["must_read"]}
    assert ITEMS <= sqlite_rows < ROW_BUDGET
    print(f"briefing: {sqlite_rows} SQLite rows from route and company memory list reads")
    client.assert_row_budget("briefing")


def test_traversal_reads_under_budget_at_high_fanout(scale_store):
    store, _, client = scale_store

    evidence = store.traverse_context(PROJECT, QUERY, max_hops=3)

    assert evidence and all(item.metadata["graph_hops"] == 2 for item in evidence)
    assert client.reads["edges"] >= 400
    client.assert_row_budget("traversal")


def test_legacy_index_retains_the_project_cap(scale_store, monkeypatch):
    store, _, client = scale_store
    monkeypatch.setattr(settings, "hcag_activation", "off")

    with pytest.raises(ProjectTooLargeToIndex):
        store.retrieve_context(PROJECT, QUERY)

    assert client.reads == {"counts": 1}
    assert not client.violations


def test_context_revision_vector_contains_only_requested_sources(scale_store):
    store, _, _ = scale_store
    with connect() as conn:
        conn.executemany(
            """INSERT INTO source_revisions
            (id,project_id,source_id,source_type,source_title,version,content_hash,content,created_at)
            VALUES (?, ?, ?, 'incident', 'Ledger retry incident', ?, ?, ?, 'now')""",
            [
                (f"rev-{index}-{version}", PROJECT, f"source-{index}", version, str(version), BODY)
                for index in range(ITEMS)
                for version in (1, 2)
            ],
        )
    brain = CompanyBrainService(store)

    assert brain.version_vector(PROJECT, ["source-399", "unknown"]) == {"source-399": 2}
    assert brain.version_vector(PROJECT, []) == {}
