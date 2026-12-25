import json
from dataclasses import replace

import pytest

from app.audit import AuditService
from app.auth.app_auth import create_dev_session
from app.core.database import connect, decode, row
from app.governance import ScopeService
from app.graph.base import GraphEvidence
from app.hcag_adapter import HCAGAdapter
from app.ingestion import IngestionService
from app.retrieval import RetrievalService
from app.swarm import ContextActivationSwarm
from app.swarm.excerpts import excerpt


def test_graph_forager_reaches_chunk_through_bounded_relationships(graph):
    project_id = "project_swarm_graph"
    graph.upsert_project({"id": project_id, "project_id": project_id, "name": "Swarm"})
    graph.upsert_service(
        {
            "id": f"{project_id}:payments_service",
            "project_id": project_id,
            "name": "payments_service",
        }
    )
    graph.upsert_file(
        {
            "id": f"{project_id}:src/payments.py",
            "project_id": project_id,
            "path": "src/payments.py",
            "filename": "payments.py",
        }
    )
    graph.upsert_chunk(
        {
            "id": "chunk_payments",
            "project_id": project_id,
            "text": "Payments are retried through the durable settlement queue.",
            "source_type": "repo_file",
            "source_title": "src/payments.py",
            "source_url": "",
            "service_names": json.dumps(["payments_service"]),
            "metadata_json": json.dumps({"source_id": "source:payments"}),
        }
    )
    graph.link(
        "SERVICE_DEFINED_IN_FILE",
        "Service",
        f"{project_id}:payments_service",
        "File",
        f"{project_id}:src/payments.py",
    )
    graph.link(
        "FILE_HAS_CHUNK",
        "File",
        f"{project_id}:src/payments.py",
        "KnowledgeChunk",
        "chunk_payments",
    )

    evidence = graph.traverse_context(
        project_id, "How does payments_service settle requests?", max_hops=2
    )

    assert [item.chunk_id for item in evidence] == ["chunk_payments"]
    assert evidence[0].metadata["graph_hops"] == 2
    assert [edge["relationship"] for edge in evidence[0].metadata["graph_path_edges"]] == [
        "SERVICE_DEFINED_IN_FILE",
        "FILE_HAS_CHUNK",
    ]


def test_ask_runs_specialists_and_persists_compiled_context(graph):
    hcag = HCAGAdapter(graph)
    ingestion = IngestionService(graph, hcag, AuditService())
    project_id = ingestion.create_project("Swarm context")
    ingestion.ingest_item(
        project_id,
        "repo_file",
        "README.md",
        "Swarm context is a Python service that indexes durable organizational knowledge.",
        source_id="readme:swarm",
    )

    result = RetrievalService(hcag).ask(
        project_id,
        "What is this repository about?",
        principal={"id": "agent-reader"},
        token_budget=500,
    )

    swarm = result["retrieval_trace"]["plan"]["context_activation_swarm"]
    assert swarm["active_run_id"]
    assert {report["agent"] for report in swarm["runs"][0]["agents"]} == {
        "sensory_activation",
        "graph_forager",
        "current_truth_historian",
    }
    assert swarm["compiled_context"]["token_count"] <= 400
    assert result["context_envelope"]["activation_run_ids"] == [swarm["active_run_id"]]
    assert "README.md" in result["context_envelope"]["compiled_context"]["content"]
    assert result["context_envelope"]["source_version_vector"] == {"readme:swarm": 1}

    stored = decode(
        row(
            "SELECT * FROM context_activation_runs WHERE id=?",
            (swarm["active_run_id"],),
        )
        or {}
    )
    assert stored["status"] == "complete"
    assert stored["principal_id"] == "agent-reader"
    assert stored["compiled_context"]["token_count"] <= 400


def test_swarm_degrades_when_one_specialist_fails(graph, monkeypatch):
    hcag = HCAGAdapter(graph)
    ingestion = IngestionService(graph, hcag, AuditService())
    project_id = ingestion.create_project("Resilient swarm")
    ingestion.ingest_item(
        project_id,
        "repo_file",
        "README.md",
        (
            "Resilient swarm is a customer notification service. "
            "It sends transactional email and delivery-status webhooks."
        ),
        source_id="doc:overview",
    )

    def fail_traversal(*args, **kwargs):
        raise RuntimeError("graph temporarily unavailable")

    monkeypatch.setattr(graph, "traverse_context", fail_traversal)
    result = RetrievalService(hcag).ask(project_id, "What is this repository about?")
    run = result["retrieval_trace"]["plan"]["context_activation_swarm"]["runs"][0]

    assert result["evidence"]
    assert run["status"] == "degraded"
    assert run["failed_agents"] == ["graph_forager"]
    assert next(report for report in run["agents"] if report["agent"] == "graph_forager")[
        "error"
    ].startswith("RuntimeError:")


def test_context_compiler_never_exceeds_its_evidence_budget(graph):
    hcag = HCAGAdapter(graph)
    ingestion = IngestionService(graph, hcag, AuditService())
    project_id = ingestion.create_project("Bounded swarm")
    swarm = ContextActivationSwarm(hcag)
    candidates = [
        GraphEvidence(
            chunk_id=f"chunk_{index}",
            text=("long source-backed evidence " * 100),
            source_type="doc",
            source_title=f"Source {index}",
            source_url="",
            metadata={"source_id": f"source:{index}"},
            score=20 - index,
        )
        for index in range(4)
    ]
    report = swarm.specialist_report(
        "test_forager",
        "test evidence",
        project_id,
        candidates,
        allowed_team_ids=None,
    )

    activation = swarm.compile(
        project_id,
        "bounded context",
        [report],
        principal_id="test",
        token_budget=100,
    )

    assert activation.compiled_context["evidence_token_budget"] == 80
    assert activation.compiled_context["token_count"] <= 80
    assert activation.evidence[0].metadata["context_truncated"] is True


QUERY = "What is the refund escalation threshold?"
FILLER = "The platform team reviewed the weekly deployment notes. "
ANSWER = "The refund escalation threshold is 400 euros."


def _passage(index, text, score):
    return GraphEvidence(
        chunk_id=f"chunk_{index}",
        text=text,
        source_type="doc",
        source_title=f"Source {index}",
        source_url="",
        metadata={"source_id": f"source:{index}"},
        score=score,
    )


def _compile(candidates, *, token_budget=1000, max_items=16):
    return ContextActivationSwarm._compile_context(
        candidates,
        query=QUERY,
        run_id="run_test",
        token_budget=token_budget,
        max_items=max_items,
    )


def test_a_long_first_passage_does_not_shut_out_the_others():
    long_passage = _passage(0, FILLER * 200, 50)
    short = [_passage(index, f"{ANSWER} Case {index}.", 20 - index) for index in range(1, 6)]

    selected, compiled = _compile([long_passage, *short])

    assert [item.chunk_id for item in selected] == [f"chunk_{index}" for index in range(6)]
    assert [item.text for item in selected[1:]] == [item.text for item in short]
    assert compiled["truncated_count"] == 1
    assert compiled["omitted_candidate_count"] == 0
    # The budget the short passages left over went back to the long one.
    assert compiled["token_count"] > 0.9 * compiled["evidence_token_budget"]


def test_a_lone_long_passage_gets_the_whole_budget():
    selected, compiled = _compile([_passage(0, FILLER * 200, 50)])

    assert compiled["token_count"] > 0.9 * compiled["evidence_token_budget"]
    assert selected[0].metadata["context_truncated"] is True
    assert selected[0].metadata["original_token_count"] == len(FILLER) * 200 // 4


def test_a_shortened_passage_keeps_the_part_that_answers_the_question():
    selected, _ = _compile([_passage(0, FILLER * 200 + ANSWER, 50)])

    assert ANSWER in selected[0].text
    assert selected[0].text.startswith("…")


def test_a_shortened_passage_without_a_match_keeps_its_opening():
    text = "Opening line of the notes.\n" + FILLER * 200
    selected, _ = _compile([_passage(0, text, 50)])

    assert selected[0].text.startswith("Opening line of the notes.")
    assert selected[0].text.endswith("…")


@pytest.mark.parametrize("token_budget", [1, 5, 20, 100, 500, 1000, 6000])
def test_the_compiled_context_stays_inside_every_budget(token_budget):
    candidates = [
        _passage(index, (FILLER * 40 + ANSWER + "\n") * (index % 3 + 1), 30 - index)
        for index in range(20)
    ]

    selected, compiled = _compile(candidates, token_budget=token_budget)

    assert compiled["token_count"] <= compiled["evidence_token_budget"]
    assert len(selected) + compiled["omitted_candidate_count"] == len(candidates)
    assert all(item.text.strip() for item in selected)


def test_only_relevant_well_ranked_passages_count_as_left_out():
    kept = [_passage(index, f"{ANSWER} Case {index}.", 40 - index) for index in range(2)]
    # The second passage of a kept source waits for the first of every other one.
    relevant = replace(_passage(2, f"{ANSWER} Case 2.", 39.5), source_title="Source 0")
    off_topic = replace(_passage(3, FILLER, 39.5), source_title="Source 0")
    weak = _passage(4, f"{ANSWER} Case 4.", 1)

    _, compiled = _compile([kept[0], relevant, off_topic, kept[1], weak], max_items=2)

    assert compiled["selected_evidence_ids"] == ["chunk_0", "chunk_1"]
    assert compiled["omitted_candidate_count"] == 3
    assert compiled["omitted_relevant_count"] == 1
    assert compiled["truncated_count"] == 0


@pytest.mark.parametrize("limit", [0, 3, 10, 60, 200, 900])
def test_an_excerpt_is_verbatim_and_never_longer_than_its_limit(limit):
    text = "\n".join(f"Line {index} covers topic {index}." for index in range(80))

    result = excerpt(text, limit, {"45"})

    assert len(result) <= limit
    assert all(piece.strip() in text for piece in result.split("…"))
    if limit >= 60:
        assert "Line 45 covers topic 45." in result


def test_an_excerpt_joins_matches_from_different_places():
    text = "Refunds need approval.\n" + FILLER * 40 + "\nThe threshold is 400 euros."

    result = excerpt(text, 300, {"refund", "threshold"})

    assert "Refunds need approval." in result
    assert "The threshold is 400 euros." in result
    assert "\n…\n" in result


def test_specialists_cannot_compile_evidence_outside_team_scope(graph):
    session = create_dev_session("swarm-owner@company.test", "Swarm Owner")
    workspace_id = session["user"]["active_workspace_id"]
    hcag = HCAGAdapter(graph)
    ingestion = IngestionService(graph, hcag, AuditService())
    project_id = ingestion.create_project("Scoped swarm")
    with connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO workspace_projects VALUES (?,?)",
            (workspace_id, project_id),
        )
    scopes = ScopeService()
    platform = scopes.create_team(workspace_id, "Platform")
    finance = scopes.create_team(workspace_id, "Finance")
    ingestion.ingest_item(
        project_id,
        "doc",
        "Private launch plan",
        "The secret launch codename is winter-orchid.",
        source_id="private:launch",
        metadata={"team_ids": [platform["id"]]},
    )

    result = RetrievalService(hcag).ask(
        project_id,
        "What is the secret launch codename?",
        principal={"id": "finance-agent"},
        allowed_team_ids=[finance["id"]],
    )
    run_id = result["context_envelope"]["activation_run_ids"][-1]
    stored = decode(row("SELECT * FROM context_activation_runs WHERE id=?", (run_id,)) or {})

    assert result["evidence"] == []
    assert "winter-orchid" not in stored["compiled_context"]["content"]
    assert stored["selected_evidence_ids"] == []


def test_swarm_returns_partial_results_when_one_job_times_out(graph, monkeypatch):
    """When one retrieval job exceeds its timeout, the swarm still returns
    results from the jobs that completed in time."""
    import time

    hcag = HCAGAdapter(graph)
    ingestion = IngestionService(graph, hcag, AuditService())
    project_id = ingestion.create_project("Timeout resilience")
    ingestion.ingest_item(
        project_id,
        "repo_file",
        "README.md",
        "Timeout resilience service handles graceful degradation.",
        source_id="doc:readme",
    )

    original_traverse = graph.traverse_context

    def slow_traverse(*args, **kwargs):
        time.sleep(2)
        return original_traverse(*args, **kwargs)

    monkeypatch.setattr(graph, "traverse_context", slow_traverse)
    swarm = ContextActivationSwarm(hcag)
    route = hcag.route_query(project_id, "What does this service do?")

    started = time.monotonic()
    reports = swarm.collect_project(
        project_id,
        "What does this service do?",
        route,
        allowed_team_ids=None,
        job_timeout_seconds=0.5,
    )
    # The answer moves on at the timeout; it does not wait for the slow job
    # (it used to, which held a workspace answer for a minute in production).
    assert time.monotonic() - started < 1.5

    statuses = {r.agent: r.status for r in reports}
    assert statuses["graph_forager"] == "timeout"
    assert statuses["sensory_activation"] == "complete"
    assert statuses["current_truth_historian"] == "complete"

    completed = [r for r in reports if r.status == "complete"]
    assert len(completed) >= 2
    all_candidates = [c for r in completed for c in r.candidates]
    assert any("README.md" in c.source_title for c in all_candidates)


def test_swarm_timeout_job_includes_elapsed_time_and_error(graph, monkeypatch):
    """Timed-out jobs report how long they ran and a descriptive error."""
    import time

    hcag = HCAGAdapter(graph)
    swarm = ContextActivationSwarm(hcag)
    ingestion = IngestionService(graph, hcag, AuditService())
    project_id = ingestion.create_project("Timeout detail")

    def slow_retrieve(*args, **kwargs):
        time.sleep(2)
        return []

    monkeypatch.setattr(hcag, "retrieve_context", slow_retrieve)
    route = hcag.route_query(project_id, "test query")

    reports = swarm.collect_project(
        project_id,
        "test query",
        route,
        allowed_team_ids=None,
        job_timeout_seconds=0.3,
    )

    timed_out = [r for r in reports if r.status == "timeout"]
    assert len(timed_out) >= 1

    timed_out_report = timed_out[0]
    assert timed_out_report.error
    assert "timed out" in timed_out_report.error.casefold()
    assert timed_out_report.latency_ms >= 300


def test_all_jobs_complete_within_timeout_returns_all_results(graph):
    """When all jobs complete in time, all results are returned with status complete."""
    hcag = HCAGAdapter(graph)
    ingestion = IngestionService(graph, hcag, AuditService())
    project_id = ingestion.create_project("Fast swarm")
    ingestion.ingest_item(
        project_id,
        "repo_file",
        "fast.py",
        "Fast operations complete quickly.",
        source_id="doc:fast",
    )
    swarm = ContextActivationSwarm(hcag)
    route = hcag.route_query(project_id, "What is fast?")

    reports = swarm.collect_project(
        project_id,
        "What is fast?",
        route,
        allowed_team_ids=None,
        job_timeout_seconds=30.0,
    )

    statuses = {r.agent: r.status for r in reports}
    assert all(s == "complete" for s in statuses.values())
