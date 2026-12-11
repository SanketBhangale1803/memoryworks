"""Activity questions are answered from the work ledger, not from documents."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import routes
from app.audit import AuditService
from app.auth.app_auth import create_dev_session
from app.core.database import connect
from app.hcag_adapter import HCAGAdapter
from app.ingestion import IngestionService
from app.retrieval import RetrievalService
from app.retrieval.work_activity import (
    activity_subjects,
    activity_timeline,
    work_activity_grounding,
)


def _project(graph) -> str:
    return IngestionService(graph, HCAGAdapter(graph), AuditService()).create_project("Repo")


def _work(
    project_id: str,
    work_id: str,
    objective: str,
    worker: str = "",
    status="completed",
    updated_at: str = "2026-12-09T10:00:00Z",
):
    with connect() as conn:
        conn.execute(
            "INSERT INTO memory_work (id,project_id,objective,status,worker,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (work_id, project_id, objective, status, worker, updated_at, updated_at),
        )


def _bulk_work(project_id: str, count: int):
    with connect() as conn:
        conn.executemany(
            "INSERT INTO memory_work (id,project_id,objective,status,worker,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            [
                (
                    f"work_bulk_{index:03d}",
                    project_id,
                    f"[DeepSeek] Bulk task {index}",
                    "assigned",
                    "DeepSeek V4.1 Flash",
                    f"2026-12-10T10:{index // 60:02d}:{index % 60:02d}Z",
                    f"2026-12-10T10:{index // 60:02d}:{index % 60:02d}Z",
                )
                for index in range(count)
            ],
        )


def _outcome(
    project_id: str,
    outcome_id: str,
    task: str,
    actor: str,
    reason: str,
    outcome: str = "succeeded",
):
    with connect() as conn:
        conn.execute(
            "INSERT INTO context_events (id,project_id,query,created_at) VALUES (?,?,?,?)",
            (f"ctx_{outcome_id}", project_id, task, "2026-12-10T10:00:00Z"),
        )
        conn.execute(
            "INSERT INTO action_events (id,context_event_id,project_id,action_type,actor,target,"
            "created_at) VALUES (?,?,?,?,?,?,?)",
            (
                f"act_{outcome_id}",
                f"ctx_{outcome_id}",
                project_id,
                "Readable docstring facts",
                actor,
                "working tree",
                "2026-12-10T11:00:00Z",
            ),
        )
        conn.execute(
            "INSERT INTO outcome_events (id,context_event_id,action_event_id,project_id,outcome,"
            "reason,observed_at,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (
                outcome_id,
                f"ctx_{outcome_id}",
                f"act_{outcome_id}",
                project_id,
                outcome,
                reason,
                "2026-12-10T11:00:00Z",
                "2026-12-10T11:00:00Z",
            ),
        )


def _outcome_without_action(project_id: str, outcome_id: str, task: str, reason: str):
    with connect() as conn:
        conn.execute(
            "INSERT INTO context_events (id,project_id,query,created_at) VALUES (?,?,?,?)",
            (f"ctx_{outcome_id}", project_id, task, "2026-12-10T12:00:00Z"),
        )
        conn.execute(
            "INSERT INTO outcome_events (id,context_event_id,action_event_id,project_id,outcome,"
            "reason,observed_at,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (
                outcome_id,
                f"ctx_{outcome_id}",
                None,
                project_id,
                "succeeded",
                reason,
                "2026-12-10T12:00:00Z",
                "2026-12-10T12:00:00Z",
            ),
        )


def test_activity_subjects():
    assert activity_subjects("Show me what deepseek has been working on") == ["deepseek"]
    assert "gpt" in activity_subjects("What tasks did GPT finish?")
    assert activity_subjects("how does the admission gate work") == []


def test_worker_activity_lists_tagged_work_and_outcomes(graph):
    project_id = _project(graph)
    _work(project_id, "work_1", "[DeepSeek] Readable docstring facts", status="completed")
    _work(project_id, "work_2", "Compact packets", worker="DeepSeek", status="in_review")
    _work(project_id, "work_3", "[GPT] Activated traversal", worker="GPT")
    _outcome(
        project_id,
        "out_1",
        "[DeepSeek] Readable docstring facts",
        "opencode",
        "extraction.py; 14 tests passed",
    )

    grounded, evidence = work_activity_grounding("what has deepseek been working on", [project_id])
    assert grounded["sufficient"] and grounded["answer_kind"] == "work_activity"
    assert "work_1" in grounded["answer"] and "work_2" in grounded["answer"]
    assert "work_3" not in grounded["answer"]
    assert "14 tests passed" in grounded["answer"]
    assert {item.source_type for item in evidence} == {"memory_work", "work_outcome"}
    assert set(grounded["supporting_chunk_ids"]) == {item.chunk_id for item in evidence}
    titles = [item.source_title for item in evidence]
    assert len(titles) == len(set(titles))


def test_topic_progress_is_not_hijacked_by_the_work_ledger(graph):
    project_id = _project(graph)
    _work(project_id, "work_1", "Finish the billing migration", worker="GPT")
    assert work_activity_grounding("what is the progress on the migration", [project_id]) is None
    assert work_activity_grounding("what has nobody been working on", [project_id]) is None


def test_other_projects_work_is_not_visible(graph):
    project_id, other = _project(graph), _project(graph)
    _work(other, "work_x", "[DeepSeek] Secret work")
    assert work_activity_grounding("what has deepseek been working on", [project_id]) is None


def test_ask_answers_worker_activity_from_the_ledger(graph):
    hcag = HCAGAdapter(graph)
    project_id = IngestionService(graph, hcag, AuditService()).create_project("Repo")
    _work(project_id, "work_1", "[DeepSeek] Readable docstring facts")

    result = RetrievalService(hcag).ask(project_id, "Show me what deepseek has been working on")

    assert result["answer_sufficient"] if "answer_sufficient" in result else result["sufficient"]
    assert "Readable docstring facts" in result["answer"]
    assert result.get("answer_scope") != "general_knowledge"


def test_activity_timeline_matches_worker_fields_tags_and_versions(graph):
    project_id = _project(graph)
    _work(
        project_id,
        "work_1",
        "[DeepSeek] Readable docstring facts",
        status="completed",
        updated_at="2026-12-09T10:00:00Z",
    )
    _work(
        project_id,
        "work_2",
        "Versioned worker task",
        worker="DeepSeek V4.1 Flash",
        status="in_review",
        updated_at="2026-12-10T09:00:00Z",
    )
    _work(project_id, "work_3", "[GPT] Activated traversal", worker="GPT")
    with connect() as conn:
        conn.execute(
            "INSERT INTO memory_work_events (id,work_id,event_type,summary,created_at) "
            "VALUES (?,?,?,?,?)",
            ("evt_1", "work_1", "assigned", "Assigned to DeepSeek", "2026-12-09T10:05:00Z"),
        )
    _outcome(
        project_id,
        "out_1",
        "[DeepSeek] Readable docstring facts",
        "opencode",
        "extraction.py; 14 tests passed",
    )
    _outcome(
        project_id,
        "out_2",
        "Versioned worker task",
        "DeepSeek V4.1 Flash",
        "first run failed",
        outcome="failed",
    )

    feed = activity_timeline([project_id], worker="DeepSeek")

    ids = {item["id"] for item in feed["items"]}
    assert ids == {"work_1", "work_2", "out_1", "out_2"}
    assert "work_3" not in ids
    assert feed["total"] == 4 and feed["count"] == 4 and feed["has_more"] is False
    assert feed["items"][0]["kind"] == "outcome"
    assert [item["kind"] for item in feed["items"][:2]] == ["outcome", "outcome"]
    work_1 = next(item for item in feed["items"] if item["id"] == "work_1")
    assert work_1["objective"] == "[DeepSeek] Readable docstring facts"
    assert work_1["status"] == "completed"
    assert work_1["latest_event"] == {
        "summary": "Assigned to DeepSeek",
        "event_type": "assigned",
        "created_at": "2026-12-09T10:05:00Z",
    }
    outcome = next(item for item in feed["items"] if item["id"] == "out_1")
    assert outcome["task"] == "[DeepSeek] Readable docstring facts"
    assert outcome["action"] == "Readable docstring facts"
    assert outcome["outcome"] == "succeeded"
    assert outcome["reason"] == "extraction.py; 14 tests passed"
    assert outcome["target"] == "working tree"
    assert outcome["observed_at"] == "2026-12-10T11:00:00Z"

    counts = {entry["worker"]: entry for entry in feed["workers"]}
    assert counts["DeepSeek"]["succeeded"] == 1
    assert counts["DeepSeek"]["open_work"] == 0
    assert counts["DeepSeek V4.1 Flash"]["open_work"] == 1
    assert counts["DeepSeek V4.1 Flash"]["failed"] == 1
    assert counts["opencode"]["outcomes"] == 1


def test_activity_timeline_accepts_a_versioned_worker_name(graph):
    project_id = _project(graph)
    _work(project_id, "work_1", "[DeepSeek] Tagged", updated_at="2026-12-09T10:00:00Z")
    _work(
        project_id,
        "work_2",
        "Versioned worker task",
        worker="DeepSeek V4.1 Flash",
        updated_at="2026-12-10T09:00:00Z",
    )

    feed = activity_timeline([project_id], worker="DeepSeek V4.1 Flash")

    assert [item["id"] for item in feed["items"]] == ["work_2"]
    assert feed["workers"][0]["worker"] == "DeepSeek V4.1 Flash"


def test_activity_timeline_includes_outcomes_without_an_action_row(graph):
    project_id = _project(graph)
    _outcome_without_action(project_id, "out_bare", "[DeepSeek] Bare outcome", "no action row")

    feed = activity_timeline([project_id], worker="DeepSeek")

    assert feed["total"] == 1
    item = feed["items"][0]
    assert item["kind"] == "outcome"
    assert item["action"] == "" and item["target"] == ""
    # With no action row there is no actor, so only the tag names the worker.
    assert item["workers"] == ["DeepSeek"]
    assert item["reason"] == "no action row"
    counts = {entry["worker"]: entry for entry in feed["workers"]}
    assert set(counts) == {"DeepSeek"}
    assert counts["DeepSeek"]["succeeded"] == 1


def test_activity_timeline_never_shows_another_projects_work(graph):
    project_id, other = _project(graph), _project(graph)
    _work(other, "work_x", "[DeepSeek] Secret work")
    _outcome(other, "out_x", "[DeepSeek] Secret outcome", "opencode", "secret")

    feed = activity_timeline([project_id], worker="DeepSeek")

    assert feed["items"] == []
    assert feed["total"] == 0
    assert feed["workers"] == []
    assert activity_timeline([project_id])["items"] == []


def test_activity_timeline_paginates_more_than_two_hundred_items(graph):
    project_id = _project(graph)
    _bulk_work(project_id, 250)

    first = activity_timeline([project_id], limit=100)
    second = activity_timeline([project_id], limit=100, offset=100)
    third = activity_timeline([project_id], limit=100, offset=200)

    assert (first["count"], first["total"], first["has_more"]) == (100, 250, True)
    assert (second["count"], second["has_more"]) == (100, True)
    assert (third["count"], third["has_more"]) == (50, False)
    assert not ({item["id"] for item in first["items"]} & {item["id"] for item in third["items"]})
    assert not ({item["id"] for item in first["items"]} & {item["id"] for item in second["items"]})
    assert {item["workers"][0] for item in first["items"]} == {"DeepSeek V4.1 Flash"}
    counts = {entry["worker"]: entry for entry in first["workers"]}
    assert counts["DeepSeek"]["work_items"] == 250
    assert counts["DeepSeek"]["open_work"] == 250
    assert counts["DeepSeek V4.1 Flash"]["work_items"] == 250


def test_activity_timeline_filters_by_since_and_rejects_bad_dates(graph):
    project_id = _project(graph)
    _work(project_id, "work_old", "[DeepSeek] Old", updated_at="2026-12-08T10:00:00Z")
    _work(
        project_id,
        "work_new",
        "[DeepSeek] New",
        status="assigned",
        updated_at="2026-12-10T10:00:00Z",
    )

    feed = activity_timeline([project_id], worker="DeepSeek", since="2026-12-09")

    assert [item["id"] for item in feed["items"]] == ["work_new"]
    assert feed["since"] == "2026-12-09"
    with pytest.raises(ValueError, match="since"):
        activity_timeline([project_id], since="last Tuesday-ish")


def test_activity_route_is_scoped_and_validates_since(graph):
    hcag = HCAGAdapter(graph)
    ingestion = IngestionService(graph, hcag, AuditService())
    session = create_dev_session("activity-owner@example.test", "Activity owner")
    project_id = ingestion.create_project(
        "Activity repo", workspace_id=session["user"]["active_workspace_id"]
    )
    _work(
        project_id,
        "work_route",
        "[DeepSeek] Route task",
        worker="DeepSeek V4.1 Flash",
        status="in_review",
    )
    app = FastAPI()
    app.include_router(routes.router)
    client = TestClient(app, headers={"Authorization": f"Bearer {session['token']}"})

    response = client.get(
        "/api/work/activity", params={"project_id": project_id, "worker": "DeepSeek"}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["id"] for item in body["items"]] == ["work_route"]
    assert {entry["worker"] for entry in body["workers"]} == {
        "DeepSeek",
        "DeepSeek V4.1 Flash",
    }
    assert body["workers"][0]["open_work"] == 1

    invalid = client.get("/api/work/activity", params={"since": "not-a-date"})
    assert invalid.status_code == 422
    assert (
        TestClient(app).get("/api/work/activity", params={"project_id": project_id}).status_code
        == 401
    )
