"""Personal documents and first-person narration must not become company rules."""

from __future__ import annotations

import pytest

from app.audit import AuditService
from app.core.database import rows
from app.hcag_adapter import HCAGAdapter
from app.ingestion import IngestionService
from app.memory.company import CompanyMemoryService
from app.memory.extraction import extract_atomic_memories

COVER_LETTER = (
    "Dear Hiring Team, I am writing to apply for the Senior Software Engineer role.\n\n"
    "This work required me to think constantly about reliability and scale.\n\n"
    "The part I am most proud of is a policy layer I designed called AgentGate.\n\n"
    "I understand distributed systems deeply and have led several migrations."
)

RESUME = (
    "Jane Doe\n"
    "Software Engineer\n"
    "Experience\n"
    "I designed AgentGate, a policy engine used by several teams.\n"
    "The part I am most proud of is the AgentGate rollout.\n"
    "I understand reliability and incident response."
)


def _kinds(title: str, content: str, source_type: str = "doc") -> set[str]:
    return {
        kind
        for kind, _subject, _statement, _confidence in extract_atomic_memories(
            title, content, source_type, {}
        )
    }


def test_cover_letter_sentences_never_become_policy_or_incident():
    kinds = _kinds("Cover Letter", COVER_LETTER, "upload")

    assert "policy" not in kinds
    assert "incident" not in kinds


@pytest.mark.parametrize(
    "title",
    [
        "Resume",
        "Jane Doe - CV",
        "Cover Letter",
        "Personal Statement",
    ],
)
def test_personal_titles_suppress_policy_and_incident(title):
    kinds = _kinds(
        title,
        "Refunds over $500 must be approved by finance. "
        "The billing service failed during the migration.",
        "upload",
    )

    assert "policy" not in kinds
    assert "incident" not in kinds


def test_a_resume_yields_no_policy_incident_decision_or_procedure():
    kinds = _kinds("Resume", RESUME, "upload")

    assert not kinds & {"policy", "incident", "decision", "procedure"}


def test_a_real_policy_document_still_yields_a_policy():
    kinds = _kinds("Refund Policy", "Refunds over $500 must be approved by finance.", "document")

    assert kinds == {"policy"}


def test_an_engineering_postmortem_still_yields_an_incident():
    kinds = _kinds(
        "Postmortem: checkout outage",
        "The checkout service failed for 47 minutes after a rollback of the database migration.",
        "incident",
    )

    assert kinds == {"incident"}


@pytest.mark.parametrize(
    "content",
    [
        "I designed the billing service and I understand the policy.",
        "I am most proud of the layer I designed.",
        "I understand that deploys must be approved by an owner.",
        "I designed a service that failed during the migration.",
    ],
)
def test_first_person_narration_is_never_policy_or_incident(content):
    kinds = _kinds("Engineering notes", content)

    assert "policy" not in kinds
    assert "incident" not in kinds


@pytest.mark.parametrize(
    "content",
    [
        "The policy layer is critical to AgentGate.",
        "The layer I designed handles policy checks.",
        "The part I am most proud of is a policy layer I designed called AgentGate.",
    ],
)
def test_an_incident_needs_an_event_not_just_policy_or_layer_words(content):
    assert "incident" not in _kinds("Engineering notes", content)


def test_reingesting_a_cover_letter_retires_the_old_policy_memory(graph):
    ingestion = IngestionService(graph, HCAGAdapter(graph), AuditService())
    memory = CompanyMemoryService(graph)
    project_id = ingestion.create_project("Personal documents")
    source_id = "drive:cover-letter"
    legacy = memory.create(
        project_id,
        "policy",
        "the part i am most proud of",
        "The part I am most proud of is a policy layer I designed called AgentGate.",
        [source_id],
        0.9,
        {"company": "", "project": project_id, "repo": "", "service": "", "person": ""},
    )

    ingestion.ingest_item(project_id, "upload", "Cover Letter", COVER_LETTER, source_id=source_id)

    retired = rows("SELECT is_latest,valid_to FROM memory_units WHERE id=?", (legacy["id"],))[0]
    assert retired["is_latest"] == 0
    assert retired["valid_to"]
    assert not {unit["type"] for unit in memory.list(project_id, latest=True)} & {
        "policy",
        "incident",
    }
