"""A briefing shows how earlier attempts at similar work ended."""

import pytest
from fastapi.testclient import TestClient

from app.auth.api_keys import create_api_key
from app.auth.app_auth import create_dev_session, create_workspace
from app.core.database import connect
from app.governance.scopes import ScopeService
from app.main import app
from app.memory import briefing
from app.outcomes import record_context
from app.outcomes.attempts import prior_attempts
from app.outcomes.ledger import record_action_outcome

WORKSPACE = "ws_attempts"
PROJECT = "prj_attempts"
TASK = "[GPT] Improve conversation recall with bounded retrieval"


@pytest.fixture(autouse=True)
def database(graph):
    from app.core.database import init_db

    init_db()


def served(task=TASK, *, workspace=WORKSPACE, project=PROJECT, scope="briefing", evidence=()):
    return record_context(
        project_id=project,
        query=f"[briefing] {task}",
        result={"answer": "h", "answer_scope": scope, "evidence": list(evidence)},
        workspace_id=workspace,
    )


def report(context_id, action, outcome="partial", *, workspace=WORKSPACE, **fields):
    return record_action_outcome(
        context_event_id=context_id,
        workspace_id=workspace,
        action_type=action,
        outcome=outcome,
        **{"signal": "agent", **fields},
    )


def find(task, **fields):
    return prior_attempts(WORKSPACE, PROJECT, task, **fields)


def test_a_rejected_approach_is_found_by_what_was_tried():
    context_id = served()
    report(
        context_id,
        "reject_per_turn_vector_promotion",
        reason="Recall fell 3 points on the paired run.",
        target="https://github.com/acme/app/pull/22",
    )

    [attempt] = find("Promote per-turn vectors during ranking")

    assert attempt["briefing_id"] == context_id
    assert attempt["action"] == "reject_per_turn_vector_promotion"
    assert attempt["outcome"] == "partial"
    assert attempt["reason"] == "Recall fell 3 points on the paired run."
    assert attempt["target"] == "https://github.com/acme/app/pull/22"
    assert attempt["task"] == "Improve conversation recall with bounded retrieval"
    assert attempt["signal"] == "agent"
    assert attempt["verified_outcome"] == ""


@pytest.mark.parametrize(
    "task",
    [
        "Fix the landing page hero animation",
        "Improve the landing page",  # shares only a common verb
        "Export conversation transcripts",  # shares one real word
        "fix it",
    ],
)
def test_unrelated_work_is_not_shown(task):
    report(served(), "tune_bounded_recall")
    assert find(task) == []


def test_one_long_job_does_not_crowd_out_the_others():
    long_job = served("Shrink work packets for agents")
    for step in range(6):
        report(long_job, f"shrink_step_{step}")
    other = served("Shrink work packets in the queue")
    report(other, "compact_queue", "succeeded")

    found = find("Shrink work packets")

    assert [item["briefing_id"] for item in found].count(long_job) == 2
    assert other in {item["briefing_id"] for item in found}


def test_an_unknown_outcome_teaches_nothing():
    report(served(), "tune_bounded_recall", "unknown")
    assert find(TASK) == []


def test_a_github_delivery_overrules_the_agents_own_report():
    context_id = served()
    report(context_id, "tune_bounded_recall", "succeeded")
    report(
        context_id,
        "workflow_completed",
        "failed",
        signal="ci",
        idempotency_key="run-1",
        observed_at="2027-01-01T00:00:00Z",
    )

    [attempt] = find(TASK)

    assert attempt["action"] == "tune_bounded_recall"
    assert attempt["outcome"] == "succeeded"
    assert attempt["verified_outcome"] == "failed"


def test_a_report_cannot_verify_itself_by_calling_itself_ci():
    report(served(), "tune_bounded_recall", "succeeded", signal="ci")

    [attempt] = find(TASK)

    assert attempt["verified_outcome"] == ""
    assert attempt["signal"] == "agent"


def test_a_delivery_stands_alone_when_no_agent_reported():
    report(served(), "pr_merged", "succeeded", signal="github", idempotency_key="pr-1")

    [attempt] = find(TASK)

    assert attempt["signal"] == "github"
    assert attempt["verified_outcome"] == "succeeded"


def test_attempts_never_cross_a_workspace_project_or_surface():
    other_workspace = served(workspace="ws_other")
    report(other_workspace, "tune_bounded_recall", workspace="ws_other")
    report(served(project="prj_other"), "tune_bounded_recall")
    report(served(scope="project"), "tune_bounded_recall")

    assert find(TASK) == []
    assert prior_attempts("", PROJECT, TASK) == []
    assert prior_attempts(WORKSPACE, "", TASK) == []


def test_an_attempt_built_on_restricted_evidence_stays_with_its_team():
    scopes = ScopeService()
    owner = create_dev_session("attempts-owner@example.com", "Owner")
    workspace = create_workspace("Attempts", owner["token"])
    team = scopes.create_team(workspace["id"], "Private")["id"]
    with connect() as conn:
        conn.execute(
            "INSERT INTO projects (id,name,status,created_at,updated_at) VALUES (?,?,?,?,?)",
            (PROJECT, "P", "ready", "2026-01-01", "2026-01-01"),
        )
    scopes.bind_source(PROJECT, "doc:private", [team])
    report(served(evidence=[{"source_id": "doc:private"}]), "tune_bounded_recall")

    assert find(TASK, allowed_team_ids=[]) == []
    assert len(find(TASK, allowed_team_ids=[team])) == 1


def test_long_reports_are_clipped_to_one_line():
    report(served(), "tune_bounded_recall", reason="line one\n\n" + "x" * 900)

    [attempt] = find(TASK)

    assert "\n" not in attempt["reason"]
    assert len(attempt["reason"]) == 400


def build(attempts):
    return briefing.build(
        task="restart the payments pool",
        service="payments",
        project_id=PROJECT,
        search=lambda *args, **kwargs: {"results": []},
        list_by_kind=lambda kind, project_id: [],
        precedents=lambda task: [],
        attempts=attempts,
    )


def test_attempts_do_not_pass_for_company_memory():
    without, with_one = build(lambda task: []), build(lambda task: [{"attempt_id": "out_1"}])

    assert with_one["prior_attempts"] == [{"attempt_id": "out_1"}]
    assert with_one["verdict"] == without["verdict"] == "no_memory"
    assert with_one["memory_count"] == 0
    assert with_one["headline"].startswith(without["headline"])
    assert "prior_attempts" in with_one["headline"]


def test_a_failed_attempt_lookup_makes_the_briefing_partial():
    def broken(task):
        raise RuntimeError("ledger unavailable")

    brief = build(broken)

    assert brief["prior_attempts"] == []
    assert brief["failure_state"] == "partial"


def test_the_next_briefing_shows_what_the_last_agent_reported():
    owner = create_dev_session("loop-owner@example.com", "Loop Owner")
    workspace = create_workspace("Loop", owner["token"])
    with connect() as conn:
        conn.execute(
            "INSERT INTO projects (id,name,status,created_at,updated_at) VALUES (?,?,?,?,?)",
            (PROJECT, "P", "ready", "2026-01-01", "2026-01-01"),
        )
        conn.execute("INSERT INTO workspace_projects VALUES (?,?)", (workspace["id"], PROJECT))
    key = create_api_key("Loop", workspace["id"], owner["user"]["id"])
    client = TestClient(app, headers={"Authorization": f"Bearer {key['api_key']}"})

    def brief(task):
        response = client.post("/api/briefings", json={"task": task, "project_id": PROJECT})
        response.raise_for_status()
        return response.json()

    first = brief("Cache checkout sessions in memcached")
    assert first["prior_attempts"] == []
    client.post(
        "/api/briefings/outcome",
        json={
            "briefing_id": first["briefing_id"],
            "action": "rejected_memcached_sessions",
            "outcome": "failed",
            "reason": "Sessions were evicted under load.",
        },
    ).raise_for_status()

    [attempt] = brief("Move checkout sessions into memcached")["prior_attempts"]

    assert attempt["outcome"] == "failed"
    assert attempt["reason"] == "Sessions were evicted under load."
