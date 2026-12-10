"""Activity questions are answered from the work ledger, not from documents."""

from __future__ import annotations

from app.audit import AuditService
from app.core.database import connect
from app.hcag_adapter import HCAGAdapter
from app.ingestion import IngestionService
from app.retrieval import RetrievalService
from app.retrieval.work_activity import activity_subjects, work_activity_grounding


def _project(graph) -> str:
    return IngestionService(graph, HCAGAdapter(graph), AuditService()).create_project("Repo")


def _work(project_id: str, work_id: str, objective: str, worker: str = "", status="completed"):
    with connect() as conn:
        conn.execute(
            "INSERT INTO memory_work (id,project_id,objective,status,worker,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (work_id, project_id, objective, status, worker, "2026-12-09T10:00:00Z", work_id),
        )


def _outcome(project_id: str, outcome_id: str, task: str, actor: str, reason: str):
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
                "succeeded",
                reason,
                "2026-12-10T11:00:00Z",
                "2026-12-10T11:00:00Z",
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
