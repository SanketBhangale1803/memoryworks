import json
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import routes
from app.audit import AuditService
from app.auth.app_auth import create_dev_session
from app.core.config import settings
from app.core.database import SCHEMA, _migrate_columns, connect, new_id, utcnow
from app.hcag_adapter import HCAGAdapter
from app.ingestion import IngestionService
from app.memory import CompanyBrainService
from app.retrieval import RetrievalService
from app.retrieval.semantic import get_reranker, get_semantic_provider
from app.work import MemoryWorkService


def _services(graph):
    settings.runbook_embedding_provider = "deterministic"
    settings.runbook_reranker_provider = "disabled"
    get_semantic_provider.cache_clear()
    get_reranker.cache_clear()
    audit = AuditService()
    hcag = HCAGAdapter(graph)
    ingestion = IngestionService(graph, hcag, audit)
    work = MemoryWorkService(
        RetrievalService(hcag, audit),
        CompanyBrainService(graph),
        audit,
    )
    return ingestion, work


def test_memory_work_creates_source_backed_portable_agent_packet(graph):
    ingestion, work = _services(graph)
    project_id = ingestion.create_project("Orion checkout")
    ingestion.ingest_item(
        project_id,
        "report",
        "Orion release plan",
        (
            "Release train Orion ships on Tuesday. Checkout deployment is blocked "
            "until database migration M42 completes. The Platform team owns M42."
        ),
        source_id="doc:orion-release",
        source_url="https://company.test/orion-release",
    )

    result = work.create(
        project_id,
        "Prepare a release readiness brief for Orion and checkout migration M42.",
        workspace_id="ws_test",
        requested_by="Test operator",
    )

    assert result["status"] == "completed"
    assert result["artifact_id"]
    assert result["context"]["evidence"]
    assert result["context"]["evidence"][0]["relevance"] > 0
    assert result["agent_packet"]["context"]["evidence"]
    assert result["agent_packet"]["constraints"]
    assert {step["step_type"] for step in result["steps"]} == {
        "context",
        "deliverable",
        "verification",
    }


def _assignment_project(ingestion, *, workspace_id=""):
    project_id = ingestion.create_project("Orion checkout", workspace_id=workspace_id)
    ingestion.ingest_item(
        project_id,
        "report",
        "Orion release plan",
        "Orion checkout cannot ship before database migration M42. The Platform team owns M42.",
        source_id="doc:orion-release",
    )
    return project_id


def test_worker_assignment_moves_through_execution_and_verification(graph, monkeypatch):
    ingestion, work = _services(graph)
    session = create_dev_session("work-owner@example.test", "Work owner")
    project_id = _assignment_project(ingestion, workspace_id=session["user"]["active_workspace_id"])
    monkeypatch.setattr(routes, "memory_work", work)
    app = FastAPI()
    app.include_router(routes.router)
    client = TestClient(app, headers={"Authorization": f"Bearer {session['token']}"})
    response = client.post(
        "/api/work",
        json={
            "project_id": project_id,
            "objective": "Prepare the Orion checkout migration M42 brief.",
            "worker": "GPT",
        },
    )
    assert response.status_code == 200, response.text
    assigned = response.json()
    assert assigned["worker"] == "GPT"
    assert assigned["status"] == "assigned", assigned["context"]
    assert assigned["artifact_id"]
    assert [(step["step_type"], step["status"]) for step in assigned["steps"]] == [
        ("context", "completed"),
        ("deliverable", "completed"),
        ("worker_execution", "waiting"),
        ("verification", "waiting"),
    ]
    execute, verify = assigned["steps"][2:]
    assert execute["connector"] == "GPT"
    complete_path = f"/api/work/{assigned['id']}/steps"
    assert client.post(f"{complete_path}/{verify['id']}/complete", json={}).status_code == 400

    result = client.post(
        f"{complete_path}/{execute['id']}/complete", json={"output": {"evidence": "Release brief"}}
    )
    assert result.status_code == 200, result.text
    review = result.json()
    assert review["status"] == "in_review"
    assert review["steps"][2]["status"] == "completed"
    assert review["steps"][3]["status"] == "waiting"
    listed = client.get("/api/work", params={"project_id": project_id}).json()
    assert (listed[0]["worker"], listed[0]["status"]) == ("GPT", "in_review")

    result = client.post(
        f"{complete_path}/{verify['id']}/complete", json={"output": {"checks": "passed"}}
    )
    assert result.status_code == 200, result.text
    completed = result.json()
    assert completed["status"] == "completed"
    assert completed["steps"][3]["status"] == "completed"
    assert [event["payload"]["status"] for event in completed["events"]] == [
        "assigned",
        "in_review",
        "completed",
    ]


@pytest.mark.parametrize("position", [2, 3])
def test_worker_can_report_failure_during_execution_or_verification(graph, position):
    ingestion, work = _services(graph)
    assigned = work.create(
        _assignment_project(ingestion),
        "Prepare the Orion checkout migration M42 brief.",
        worker="Claude",
    )
    work_id = assigned["id"]
    if position == 3:
        work.complete_step(work_id, assigned["steps"][2]["id"], {}, "Claude")
    failed_step = assigned["steps"][position]["id"]
    output = {"outcome": "failed", "reason": "Migration evidence could not be verified"}
    failed = work.complete_step(work_id, failed_step, output, "Claude")

    assert failed["status"] == "failed"
    assert failed["steps"][position]["status"] == "failed"
    assert failed["steps"][position]["output"] == output
    assert failed["events"][-1]["event_type"] == "step.failed"
    assert failed["events"][-1]["payload"]["status"] == "failed"
    if position == 2:
        assert failed["steps"][3]["status"] == "waiting"
        with pytest.raises(ValueError, match="in_review"):
            work.complete_step(work_id, failed["steps"][3]["id"], {}, "Claude")
    with pytest.raises(ValueError):
        work.complete_step(work_id, failed_step, {}, "Claude")
    assert work.get(work_id, detail="full")["events"] == failed["events"]


def test_worker_assignment_is_blocked_when_context_is_insufficient(graph):
    ingestion, work = _services(graph)
    result = work.create(
        ingestion.create_project("Empty project"),
        "Prepare the Orion checkout migration M42 brief.",
        worker="DeepSeek",
    )
    assert result["worker"] == "DeepSeek"
    assert result["status"] == "blocked_context"
    assert [(step["step_type"], step["status"]) for step in result["steps"]] == [
        ("context", "blocked")
    ]


def _blocked_work(graph, objective, worker=""):
    ingestion, work = _services(graph)
    blocked = work.create(ingestion.create_project("Empty project"), objective, worker=worker)
    assert blocked["status"] == "blocked_context"
    return work, blocked["id"], blocked["steps"][0]["id"]


@pytest.mark.parametrize(("outcome", "status"), [("succeeded", "completed"), ("failed", "failed")])
def test_blocked_work_is_closed_with_evidence(graph, outcome, status):
    work, work_id, step_id = _blocked_work(graph, "Prepare the Orion M42 brief.", "GPT")
    output = {"outcome": outcome, "evidence": "https://github.test/acme/orion/pull/7"}

    closed = work.complete_step(work_id, step_id, output, "Claude")

    assert closed["status"] == status
    # The record still says the context was insufficient.
    assert [(step["step_type"], step["status"]) for step in closed["steps"]] == [
        ("context", "blocked"),
        ("verification", status),
    ]
    assert closed["steps"][1]["output"] == output
    assert closed["steps"][1]["resolved_by"] == "Claude"
    assert closed["events"][-1]["event_type"] == f"work.{status}"
    assert closed["events"][-1]["payload"]["previous_status"] == "blocked_context"

    with pytest.raises(ValueError, match="no longer blocked"):
        work.complete_step(work_id, step_id, output, "Claude")
    assert len(work.get(work_id, detail="full")["steps"]) == 2


@pytest.mark.parametrize(
    "output",
    [
        {},
        {"outcome": "succeeded"},
        {"outcome": "succeeded", "evidence": "  "},
        {"outcome": "succeeded", "evidence": ["PR 7"]},
        {"outcome": "partial", "evidence": "PR 7"},
        {"evidence": "PR 7"},
    ],
)
@pytest.mark.parametrize("worker", ["", "GPT"])
def test_blocked_work_stays_blocked_without_outcome_and_evidence(graph, output, worker):
    work, work_id, step_id = _blocked_work(graph, "Prepare the Orion M42 brief.", worker)
    with pytest.raises(ValueError, match="Closing blocked work needs"):
        work.complete_step(work_id, step_id, output, "Claude")
    unchanged = work.get(work_id, detail="full")
    assert unchanged["status"] == "blocked_context"
    assert len(unchanged["steps"]) == 1


def test_closing_blocked_work_does_not_bypass_approval(graph):
    objective = "Merge the GitHub pull request for Orion M42"
    output = {"outcome": "succeeded", "evidence": "PR 7"}
    work, work_id, step_id = _blocked_work(graph, objective)
    with pytest.raises(ValueError, match="approved"):
        work.complete_step(work_id, step_id, output, "Claude")
    assert work.get(work_id)["status"] == "blocked_context"
    # Reporting that it failed claims no unapproved action.
    failed = work.complete_step(work_id, step_id, {**output, "outcome": "failed"}, "Claude")
    assert failed["status"] == "failed"

    # A row from before the worker column is assigned by its tag.
    work, work_id, step_id = _blocked_work(graph, f"[GPT] {objective}")
    with connect() as conn:
        conn.execute("UPDATE memory_work SET worker='' WHERE id=?", (work_id,))
    assert work.complete_step(work_id, step_id, output, "Claude")["status"] == "completed"


def test_existing_work_rows_default_to_no_worker_after_migration():
    with sqlite3.connect(":memory:") as conn:
        conn.executescript(SCHEMA)
        conn.execute("ALTER TABLE memory_work DROP COLUMN worker")
        conn.execute(
            "INSERT INTO projects(id,name,status,created_at,updated_at) "
            "VALUES ('prj','Existing project','ready','then','then')"
        )
        conn.execute(
            """INSERT INTO memory_work(id,project_id,objective,status,created_at,updated_at)
            VALUES ('old','prj','Prepare brief','completed','then','then')"""
        )
        _migrate_columns(conn)
        _migrate_columns(conn)
        assert conn.execute("SELECT worker,status FROM memory_work WHERE id='old'").fetchone() == (
            "",
            "completed",
        )


def test_approved_slack_work_posts_exact_visible_message_and_records_permalink(graph):
    ingestion, work = _services(graph)
    project_id = ingestion.create_project("Launch communications")
    ingestion.ingest_item(
        project_id,
        "slack",
        "Launch channel decision",
        (
            "The launch update must be posted to Slack channel #launch after QA signs off. "
            "The update must mention the migration M42 blocker."
        ),
        source_id="slack:launch-decision",
    )

    result = work.create(
        project_id,
        "Post a Slack launch update about QA and migration M42.",
        workspace_id="ws_test",
        requested_by="Test operator",
    )
    assert result["status"] == "awaiting_approval", result["context"]["answer"]
    action = next(step for step in result["steps"] if step["step_type"] == "connector_action")

    assert action["status"] == "pending_approval"
    assert action["approval_required"] == 1
    assert "*MemoryWorks project update*" in action["input"]["message"]
    assert "Launch channel decision" in action["input"]["message"]
    with pytest.raises(ValueError, match="approved"):
        work.complete_step(result["id"], action["id"], {"message_ts": "1"}, "worker")

    class FakeSlack:
        def __init__(self):
            self.calls = []

        def post_message(self, channel_id, message):
            self.calls.append((channel_id, message))
            return {
                "channel_id": channel_id,
                "message_ts": "171234.567",
                "message": message,
                "source_url": "https://slack.test/archives/launch/p171234567",
            }

    slack = FakeSlack()
    reviewed_message = action["input"]["message"].replace(
        "*MemoryWorks project update*", "*Launch update*"
    )
    completed = work.approve_and_post_slack(
        result["id"],
        action["id"],
        "C_LAUNCH",
        reviewed_message,
        slack,
        "Approving owner",
    )

    assert slack.calls == [("C_LAUNCH", reviewed_message)]
    assert completed["status"] == "completed"
    posted = next(step for step in completed["steps"] if step["step_type"] == "connector_action")
    assert posted["output"]["message"] == reviewed_message
    assert posted["output"]["source_url"].startswith("https://slack.test/")
    assert any(event["event_type"] == "slack.posted" for event in completed["events"])
    assert (
        next(step for step in completed["steps"] if step["step_type"] == "verification")["status"]
        == "completed"
    )


def test_direct_team_notification_is_slack_action_only_and_waits_for_approval(graph):
    ingestion, work = _services(graph)
    project_id = ingestion.create_project("Team notifications")

    result = work.create(
        project_id,
        (
            "notify the team to meet at 8:00am in meeting room #18 regarding "
            "the discussion of new policies"
        ),
        workspace_id="ws_test",
        requested_by="Test operator",
    )

    action = next(step for step in result["steps"] if step["step_type"] == "connector_action")
    assert result["status"] == "awaiting_approval"
    assert result["target_connector"] == "slack"
    assert result["artifact_id"] == ""
    assert result["context"]["action_only"] is True
    assert result["context"]["evidence"] == []
    assert result["context"]["memory_units"] == []
    assert "no company memory was created" in result["context"]["answer"]
    assert action["status"] == "pending_approval"
    assert action["input"]["action_only"] is True
    assert action["input"]["message"] == (
        "*Team notification*\n\nHi everyone — please meet at 8:00am in meeting room #18 "
        "regarding the discussion of new policies."
    )


def test_direct_notification_rewrites_the_instruction_as_an_invitation(graph):
    _, work = _services(graph)

    message = work._direct_slack_message("notify the people to meet at 8")

    assert message == "*Team notification*\n\nHi everyone — please meet at 8."
    assert "notify the people" not in message.casefold()


def test_explicit_slack_update_copy_is_action_only_and_does_not_require_memory(graph):
    ingestion, work = _services(graph)
    project_id = ingestion.create_project("Launch announcement")

    result = work.create(
        project_id,
        "Draft a Slack update that we're launching Orgmemory officially",
        workspace_id="ws_test",
        requested_by="Test operator",
    )

    action = next(step for step in result["steps"] if step["step_type"] == "connector_action")
    assert result["status"] == "awaiting_approval"
    assert result["context"]["action_only"] is True
    assert action["input"]["message"] == (
        "*Team notification*\n\nHi everyone — We're launching Orgmemory officially."
    )


def test_failed_slack_post_is_visible_and_can_be_retried(graph):
    ingestion, work = _services(graph)
    project_id = ingestion.create_project("Retry communications")
    ingestion.ingest_item(
        project_id,
        "slack",
        "Launch source",
        "The launch update must mention that QA approved release R42.",
        source_id="slack:launch-source",
    )
    result = work.create(
        project_id,
        "Post a Slack update for release R42.",
        workspace_id="ws_test",
    )
    assert result["status"] == "awaiting_approval", result["context"]["answer"]
    action = next(step for step in result["steps"] if step["step_type"] == "connector_action")

    class MissingScopeSlack:
        def post_message(self, channel_id, message):
            raise ValueError("Reconnect Slack and approve chat:write")

    failed = work.approve_and_post_slack(
        result["id"],
        action["id"],
        "C_RELEASE",
        action["input"]["message"],
        MissingScopeSlack(),
        "Test operator",
    )

    assert failed["status"] == "post_failed"
    failed_step = next(step for step in failed["steps"] if step["id"] == action["id"])
    assert failed_step["status"] == "failed"
    assert "chat:write" in failed_step["output"]["error"]


def test_previously_approved_slack_handoff_can_post_after_upgrade(graph):
    ingestion, work = _services(graph)
    project_id = ingestion.create_project("Existing approved work")
    ingestion.ingest_item(
        project_id,
        "doc",
        "Release status",
        "Release R9 passed QA and is ready for the launch channel.",
        source_id="doc:r9",
    )
    result = work.create(
        project_id,
        "Post a Slack update for release R9.",
        workspace_id="ws_test",
    )
    assert result["status"] == "awaiting_approval", result["context"]["answer"]
    action = next(step for step in result["steps"] if step["step_type"] == "connector_action")
    approved = work.resolve_step(result["id"], action["id"], True, "Test operator")
    assert approved["status"] == "ready_for_worker"

    class FakeSlack:
        def post_message(self, channel_id, message):
            return {
                "channel_id": channel_id,
                "message_ts": "9.1",
                "message": message,
                "source_url": "https://slack.test/r9",
            }

    completed = work.approve_and_post_slack(
        result["id"],
        action["id"],
        "C_RELEASE",
        approved["steps"][2]["input"]["message"],
        FakeSlack(),
        "Test operator",
    )
    assert completed["status"] == "completed"


def test_memory_work_abstains_when_company_memory_is_insufficient(graph):
    ingestion, work = _services(graph)
    project_id = ingestion.create_project("Empty project")

    result = work.create(
        project_id,
        "Prepare a production launch plan for the lunar billing service.",
        workspace_id="ws_test",
    )

    assert result["status"] == "blocked_context"
    assert result["artifact_id"] == ""
    assert result["context"]["evidence"] == []
    assert result["steps"][0]["status"] == "blocked"


def test_compact_work_packet_fits_16_kb_and_keeps_every_citation(graph):
    _, work_id, evidence, _ = _large_work(graph)
    work = MemoryWorkService(retrieval=None, brain=None)

    packet = work.get(work_id)
    encoded = json.dumps(packet, separators=(",", ":"), default=str).encode()

    assert len(encoded) <= 16 * 1024
    citations = packet["context"]["evidence"]
    assert len(citations) == len(evidence)
    for citation, source in zip(citations, evidence, strict=True):
        assert citation["source_title"] == source["source_title"]
        assert citation["source_url"] == source["source_url"]
        assert citation["source_id"] == source["source_id"]
        assert len(citation["snippet"]) <= 400
        assert citation["score"] == pytest.approx(source["relevance"])
        assert "exact_chunk" not in citation

    units = packet["context"]["memory_units"]
    assert len(units) == 15
    assert all(len(unit["content"]) <= 300 for unit in units)
    assert "retrieval_trace" not in packet["context"]
    assert packet["event_count"] == 12
    assert len(packet["events"]) == 10
    assert packet["agent_packet"]["context_ref"] == "#/context"
    assert "context" not in packet["agent_packet"]
    assert packet["agent_packet"]["constraints"]


def test_full_work_packet_keeps_the_original_fields(graph):
    _, work_id, evidence, trace = _large_work(graph)
    work = MemoryWorkService(retrieval=None, brain=None)

    packet = work.get(work_id, detail="full")

    assert len(packet["context"]["evidence"]) == len(evidence)
    assert packet["context"]["evidence"][0]["exact_chunk"] == evidence[0]["exact_chunk"]
    assert packet["context"]["retrieval_trace"] == trace
    assert len(packet["context"]["memory_units"]) == 40
    assert len(packet["events"]) == 12
    assert packet["agent_packet"]["context"] == packet["context"]
    full_size = len(json.dumps(packet, separators=(",", ":"), default=str).encode())
    compact_size = len(json.dumps(work.get(work_id), separators=(",", ":"), default=str).encode())
    assert compact_size < full_size
    assert full_size > 16 * 1024


def _large_work(graph):
    """Seed a large completed work packet and return its sources for comparison."""
    project_id = new_id("prj")
    work_id = new_id("work")
    now = utcnow()
    evidence = [
        {
            "chunk_id": f"chunk_{index:02d}",
            "source_type": "repo_file",
            "source_title": f"backend/app/services/payments/worker_{index:02d}.py",
            "source_url": (
                "https://github.com/acme/payments/blob/main/backend/app/services/"
                f"payments/worker_{index:02d}.py#L120-L240"
            ),
            "source_id": f"file:{project_id}:backend/app/services/payments/worker_{index:02d}.py",
            "snippet": (
                "The payments worker retries failed reservations three times with jitter. " * 8
            )[:420],
            "exact_chunk": (
                "The payments worker retries failed reservations three times with jitter. " * 40
            )[:1900],
            "relevance": 0.81,
            "confidence": 0.81,
        }
        for index in range(20)
    ]
    memory_units = [
        {
            "id": f"mem_{index:032d}",
            "project_id": project_id,
            "type": "decision",
            "subject": f"payments worker {index}",
            "content": (
                f"Decision {index}: the payments worker retries failed reservations three "
                "times with jitter, and the Platform team owns the retry budget for every "
                "consumer in the fleet."
            ),
            "source_ids": [evidence[index % len(evidence)]["source_id"]],
            "confidence": 0.88,
        }
        for index in range(40)
    ]
    trace = {
        "query": "Prepare a release readiness brief for the payments worker",
        "route": {"domain": "payments", "subdomain": "release", "confidence": 0.9},
        "steps": [
            {
                "lane": f"lane_{index}",
                "candidates": index * 3,
                "kept": index,
                "reason": "selected source-backed evidence for the requested outcome " * 8,
            }
            for index in range(10)
        ],
    }
    context = {
        "action_only": False,
        "context_envelope_id": new_id("ctx"),
        "answer": ("The payments worker retries failed reservations three times. " * 12)[:1600],
        "answer_sufficient": True,
        "confidence": 0.81,
        "trust_score": {"score": 0.81, "level": "source_backed"},
        "evidence": evidence,
        "memory_units": memory_units,
        "related_entities": [f"payments-worker-{index}" for index in range(20)],
        "updates": [
            {
                "from_id": f"mem_{index:032d}",
                "to_id": f"mem_{index + 1:032d}",
                "relationship": "UPDATES",
                "reason": "The newer decision narrows the retry budget for the fleet. " * 3,
            }
            for index in range(20)
        ],
        "conflicts": [
            {
                "from_id": f"mem_{index:032d}",
                "to_id": f"mem_{index + 2:032d}",
                "relationship": "CONTRADICTS",
                "reason": "One source says three retries, another says five. " * 3,
            }
            for index in range(20)
        ],
        "retrieval_trace": trace,
    }
    artifact = {
        "id": new_id("art"),
        "name": "Memory Work · Payments release readiness",
        "artifact_type": "brief",
        "revisions": [
            {
                "id": new_id("arev"),
                "content": "# Payments release readiness\n\n" + "Blocked on M42. " * 400,
                "source_ids": [item["source_id"] for item in evidence],
            }
        ],
    }
    with connect() as conn:
        conn.execute(
            "INSERT INTO projects(id,name,repository,status,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?)",
            (project_id, "Payments", "", "ready", now, now),
        )
        conn.execute(
            """INSERT INTO memory_work
            (id,workspace_id,project_id,objective,status,requested_by,target_connector,
             context_envelope_id,artifact_id,confidence,context_json,created_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                work_id,
                "ws_test",
                project_id,
                "Prepare a release readiness brief for the payments worker",
                "completed",
                "Test operator",
                "",
                context["context_envelope_id"],
                artifact["id"],
                0.81,
                json.dumps(context),
                now,
                now,
            ),
        )
        for position, (step_type, output) in enumerate(
            [
                (
                    "context",
                    {"confidence": 0.81, "sources": [item["source_title"] for item in evidence]},
                ),
                ("deliverable", {"artifact_id": artifact["id"], "artifact": artifact}),
                ("verification", {"source_count": 20, "memory_count": 40}),
            ],
            start=1,
        ):
            conn.execute(
                """INSERT INTO memory_work_steps
                (id,work_id,position,step_type,title,description,status,approval_required,
                 risk_level,connector,input_json,output_json,resolved_by,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    new_id("wstep"),
                    work_id,
                    position,
                    step_type,
                    step_type.title(),
                    f"{step_type.title()} step",
                    "completed",
                    0,
                    "low",
                    "",
                    "{}",
                    json.dumps(output),
                    "",
                    now,
                    now,
                ),
            )
        for index in range(12):
            conn.execute(
                "INSERT INTO memory_work_events VALUES (?,?,?,?,?,?)",
                (
                    new_id("wevt"),
                    work_id,
                    "work.updated",
                    f"Memory Work event {index} recorded a state change.",
                    json.dumps({"status": "completed", "index": index}),
                    now,
                ),
            )
    return project_id, work_id, evidence, trace


def test_a_long_worker_brief_mentioning_messages_and_people_is_not_a_team_notification(graph):
    ingestion, work = _services(graph)
    project_id = ingestion.create_project("Worker briefs")

    objective = (
        "[GPT] Overnight: improve long-conversation memory. Link people, places and events "
        "across sessions and put the before/after numbers in each commit message."
    )
    assert not work._is_direct_notification(objective)

    result = work.create(
        project_id, objective, workspace_id="ws_test", requested_by="Test operator"
    )

    assert result["target_connector"] != "slack"
    assert result["worker"] == "GPT"
    assert not result["context"].get("action_only")


def test_direct_notification_still_recognises_polite_instructions():
    assert MemoryWorkService._is_direct_notification("Please tell the whole team we ship at 5")
    assert MemoryWorkService._is_direct_notification("can you remind everyone about standup")
    assert not MemoryWorkService._is_direct_notification(
        "Review the people page and fix the message about teams"
    )
