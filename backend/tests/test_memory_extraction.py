import pytest

from app.audit import AuditService
from app.core.database import rows
from app.hcag_adapter import HCAGAdapter
from app.ingestion import IngestionService
from app.ingestion.extractors import extract_services
from app.ingestion.maintenance import reset_project_derived_memory
from app.memory.brain import CompanyBrainService
from app.memory.company import CompanyMemoryService
from app.memory.extraction import extract_atomic_memories


def test_ingestion_creates_source_backed_atomic_memory(graph):
    ingestion = IngestionService(graph, HCAGAdapter(graph), AuditService())
    project_id = ingestion.create_project("Memory extraction")
    result = ingestion.ingest_item(
        project_id,
        "slack",
        "storage decision",
        "The team decided Instagram media should be stored in MinIO.",
        source_id="slack:42",
    )
    units = CompanyMemoryService(graph).list(project_id)
    assert result["memory_units_created"] == 1
    assert units[0]["type"] == "decision"
    assert units[0]["source_ids"] == ["slack:42"]
    assert any(edge["relationship"] == "MEMORY_DERIVED_FROM_SOURCE" for edge in graph.edges)


@pytest.mark.parametrize(
    ("kind", "content"),
    [
        ("decision", "We decided to use Postgres instead of MongoDB for the billing service."),
        ("decision", "Decision: all new services must expose a /healthz endpoint."),
        ("decision", "Decision: use GET /healthz for service readiness checks."),
        ("ownership", "The on-call rotation for checkout-api is owned by the payments team."),
        ("policy", "Policy: production deploys are frozen on Fridays after 2pm."),
        ("policy", "Company Policy: workers must use short-lived credentials."),
        ("policy", "Do not deploy checkout-api on Fridays after 2pm."),
        ("policy", "Never store card numbers in application logs."),
        ("policy", "Always call the idempotency endpoint before retrying a payment."),
        ("policy", "Don't log PII."),
        ("policy", "Don’t send billing exports to personal email addresses."),
        ("policy", "Only release managers may approve production deploys."),
        ("policy", "Do not call GET /healthz from outside the cluster."),
        ("fact", "We use Kafka for event streaming between the order and inventory services."),
        ("fact", "The billing workers store audit events in Postgres."),
        (
            "incident",
            "Incident 2026-11-03: webhook retries caused a retry storm and took down "
            "checkout-api for 40 minutes.",
        ),
    ],
)
def test_ingestion_promotes_clear_pasted_statements(graph, kind, content):
    ingestion = IngestionService(graph, HCAGAdapter(graph), AuditService())
    project_id = ingestion.create_project("Pasted knowledge")

    result = ingestion.ingest_item(
        project_id, "doc", "Pasted knowledge", content, source_id="doc:pasted-knowledge"
    )

    assert result["memory_units_created"] == 1
    (unit,) = CompanyMemoryService(graph).list(project_id)
    assert unit["type"] == kind
    assert unit["content"] == content
    assert unit["source_ids"] == ["doc:pasted-knowledge"]


@pytest.mark.parametrize(
    ("kind", "content"),
    [
        ("policy", "Deploys must be approved by an owner."),
        ("policy", "Secrets may not be committed."),
        ("policy", "Agents are prohibited from pushing to main."),
        # Nouns that look like narration verbs do not hide a policy.
        ("policy", "Changes to billing must be approved by an owner."),
        ("policy", "Docs must be updated when the public API changes."),
        ("policy", "Fixes must include a regression test."),
        ("fact", "The admission gate is required reading for new connectors."),
        ("fact", "Tests are required to pass in CI, which runs on every push."),
        (
            "fact",
            "This commit added a rule that the admission gate is required reading "
            "for new connectors.",
        ),
    ],
)
def test_policy_extraction_requires_normative_language(kind, content):
    candidates = extract_atomic_memories("Pasted knowledge", content, "doc", {})

    assert [candidate[0] for candidate in candidates] == [kind]


def test_narrated_change_is_not_a_policy():
    content = "We added a check that deploys must wait for the backup."
    candidates = extract_atomic_memories("Commit message", content, "doc", {})

    assert "policy" not in [candidate[0] for candidate in candidates]


@pytest.mark.parametrize(
    "content",
    [
        "Decision: TBD.",
        "Decision: We should do something about this soon.",
        "Some stuff is happening over there.",
        "What tools do we use for event streaming?",
        "Should we expose GET /healthz for all new services?",
        "Policy: Should checkout retries always use backoff?",
        "Do we deploy on Fridays?",
        "Should we retry?",
        "Do not deploy checkout-api on Fridays?",
        "Don't we deploy checkout-api every Friday",
        "Do not deploy checkout-api on Fridays, maybe.",
        "Don't know whether to deploy checkout-api on Fridays.",
        "Never thought we would deploy on Fridays.",
        "Always wanted to deploy checkout-api on Fridays.",
        "In my opinion we should never store card numbers in application logs.",
        "Hello, always call the idempotency endpoint before retries.",
        "Only then may we deploy checkout-api.",
        "Hello, the claim that Kafka is our event streaming tool needs a review.",
        "Good morning, hope everyone is having a good day.",
        "I think we should use Kafka for event streaming.",
        "We should switch to Kafka for event streaming.",
        "Kafka is the best event streaming tool.",
        "The order service uses Kafka, maybe.",
        "Decision: const defaultEngine = 'postgres';",
        "Owner: Priya Shah.",
    ],
)
def test_prose_extraction_rejects_unsupported_statements(content):
    assert extract_atomic_memories("Pasted knowledge", content, "doc", {}) == []


def test_repository_code_does_not_promote_ui_and_error_fragments_to_policy(graph):
    ingestion = IngestionService(graph, HCAGAdapter(graph), AuditService())
    project_id = ingestion.create_project("Strict extraction")
    ingestion.ingest_item(
        project_id,
        "repo_file",
        "src/main.jsx",
        """
        setError('Employee ID was not found in the local directory fixture.');
        const steps = [{ id: 'policy', label: 'Policy', detail: 'Caps and risk' }];
        <p className="notice warn">SAP connection is not ready.</p>
        """,
        source_id=f"file:{project_id}:src/main.jsx",
        metadata={"path": "src/main.jsx"},
    )

    assert CompanyMemoryService(graph).list(project_id) == []


def test_code_promotes_only_explicit_service_declarations(graph):
    ingestion = IngestionService(graph, HCAGAdapter(graph), AuditService())
    project_id = ingestion.create_project("Explicit services")
    ingestion.ingest_item(
        project_id,
        "repo_file",
        "backend/service.py",
        """
        SERVICE_NAME = "purchase-gateway"
        def append_sap_client():
            return "sap-client"
        """,
        source_id=f"file:{project_id}:backend/service.py",
        metadata={"path": "backend/service.py"},
    )

    units = CompanyMemoryService(graph).list(project_id)
    assert [item["subject"] for item in units] == ["purchase-gateway"]


def test_repository_structure_extracts_real_services_and_endpoints(graph):
    ingestion = IngestionService(graph, HCAGAdapter(graph), AuditService())
    project_id = ingestion.create_project("SAP services")
    result = ingestion.ingest_item(
        project_id,
        "repo_file",
        "README.md",
        """
        | Service | Module | Responsibility |
        | --- | --- | --- |
        | `sap-requisition-policy-engine` | `backend/policy.py` | Risk and approvals |
        - `POST /api/requisition/validate` — validate a request before allocation
        """,
        source_id=f"file:{project_id}:README.md",
        metadata={"path": "README.md"},
    )

    units = CompanyMemoryService(graph).list(project_id)
    assert result["memory_units_created"] == 2
    assert any("sap-requisition-policy-engine" in item["content"] for item in units)
    assert any("POST /api/requisition/validate" in item["content"] for item in units)
    assert "sap-requisition-policy-engine" in extract_services(
        "SERVICE_NAME = 'sap-requisition-policy-engine'", "backend/policy.py"
    )


def test_repository_source_cannot_cross_project_boundaries(graph):
    ingestion = IngestionService(graph, HCAGAdapter(graph), AuditService())
    project_id = ingestion.create_project(
        "Allowed repository", "https://github.com/acme/allowed.git"
    )
    try:
        ingestion.ingest_item(
            project_id,
            "repo_file",
            "README.md",
            "This repository uses FastAPI.",
            "https://github.com/acme/other/blob/main/README.md",
            source_id=f"file:{project_id}:README.md",
            metadata={"path": "README.md", "repository": "acme/other"},
        )
    except ValueError as exc:
        assert "does not match" in str(exc)
    else:
        raise AssertionError("A foreign repository source was accepted")


def test_memory_repair_removes_demo_sources_and_derived_nodes(graph):
    ingestion = IngestionService(graph, HCAGAdapter(graph), AuditService())
    project_id = ingestion.create_project("Clean project")
    ingestion.ingest_item(
        project_id,
        "repo_file",
        "README.md",
        "The purchase service is built with FastAPI.",
        source_id=f"file:{project_id}:README.md",
        metadata={"path": "README.md"},
    )
    ingestion.ingest_item(
        project_id,
        "slack",
        "Demo storage message",
        "The team decided instagram_service must use MinIO.",
        source_id="slack:demo-instagram",
    )
    graph.upsert_service(
        {
            "id": f"{project_id}:instagram_service",
            "project_id": project_id,
            "name": "instagram_service",
        }
    )
    graph.upsert_node(
        "SlackMessage",
        {"id": "slack:demo", "project_id": project_id, "content": "demo"},
    )
    graph.upsert_node(
        "Runbook",
        {"id": "runbook:demo", "project_id": project_id, "title": "demo"},
    )

    result = reset_project_derived_memory(graph, project_id, repository_only=True)

    assert result["removed_sources"] == 1
    assert {
        item["source_type"]
        for item in rows(
            "SELECT source_type FROM knowledge_items WHERE project_id=?",
            (project_id,),
        )
    } == {"repo_file"}
    assert CompanyMemoryService(graph).list(project_id) == []
    assert graph.list_nodes(project_id, "Service", 100) == []
    assert graph.list_nodes(project_id, "SlackMessage", 100) == []
    assert graph.list_nodes(project_id, "Runbook", 100) == []


def test_existing_source_revision_is_restored_to_graph_after_repair(graph):
    brain = CompanyBrainService(graph)
    project_id = IngestionService(graph, HCAGAdapter(graph), AuditService()).create_project(
        "Revision repair"
    )
    source_id = f"file:{project_id}:README.md"
    payload, created = brain.record_source_revision(
        project_id,
        source_id,
        "repo_file",
        "README.md",
        "A source-backed repository description.",
        {"path": "README.md"},
    )
    assert created is True

    graph.delete_project_nodes(project_id, ["Source", "SourceRevision"])
    restored, created = brain.record_source_revision(
        project_id,
        source_id,
        "repo_file",
        "README.md",
        "A source-backed repository description.",
        {"path": "README.md"},
    )

    assert created is False
    assert restored["id"] == payload["id"]
    assert graph.list_nodes(project_id, "Source", 10)
    assert graph.list_nodes(project_id, "SourceRevision", 10)


def test_incident_reports_are_promoted_to_memory(graph):
    ingestion = IngestionService(graph, HCAGAdapter(graph), AuditService())
    project_id = ingestion.create_project("Incident extraction")
    ingestion.ingest_item(
        project_id,
        "incident",
        "Outage: ledger-service pool exhaustion",
        "ledger-service failed for 47 minutes after a backfill opened 400 connections.",
        source_id="incident:ledger-pool",
    )

    kinds = {
        unit["type"]
        for unit in rows("SELECT type FROM memory_units WHERE project_id=?", (project_id,))
    }
    assert "incident" in kinds


def test_inflected_failure_words_still_read_as_incidents():
    for sentence in (
        "fraud-engine timeouts spike whenever payments-service raises its concurrency.",
        "The checkout worker crashed twice during the Friday deploy window.",
        "Card authorizations timed out for twenty minutes during the migration.",
    ):
        kinds = {kind for kind, *_ in extract_atomic_memories("thread", sentence, "slack", {})}
        assert kinds == {"incident"}, sentence


def test_hard_wrapped_sentences_are_extracted_whole():
    from app.memory.extraction import _prose_candidates

    doc = (
        "The register is a table in the shared database. A row older than STALE_AFTER\n"
        "is ignored: an answer whose\n"
        "process died must not hold imports back.\n"
        "\n"
        "- first item that wraps\n"
        "  onto a second line and must stay one item.\n"
        "- second item is separate.\n"
        "\n"
        "```\n"
        "deploy must run\n"
        "from the server\n"
        "```\n"
    )
    texts = [text for _, _, text, _ in _prose_candidates(doc)]

    assert not any(text.startswith("process died") for text in texts)
    assert any("an answer whose process died must not hold imports back." in t for t in texts)
    assert any(
        t == "first item that wraps onto a second line and must stay one item." for t in texts
    )
    assert not any("deploy must run from the server" in t for t in texts)


DOCSTRING_MODULE = '''
class AdmissionController:
    """Decide whether one source may enter the workspace's memory."""

    def admit(self, source):
        """Decide whether one source may enter the workspace's memory."""

async def refresh_index(path):
    """Reload the index after a repository refresh."""

def reconcile_versions(stored, incoming):
    """Keep the stored version when an import is rejected."""
'''


def test_python_docstrings_become_readable_facts():
    candidates = extract_atomic_memories(
        "admission.py",
        DOCSTRING_MODULE,
        "repo_file",
        {"path": "backend/app/admission.py"},
    )

    assert [(subject, content) for _, subject, content, _ in candidates] == [
        (
            "admission.py:admissioncontroller",
            "Class `AdmissionController` (backend/app/admission.py): "
            "Decide whether one source may enter the workspace's memory.",
        ),
        (
            "admission.py:admissioncontroller.admit",
            "Method `AdmissionController.admit` (backend/app/admission.py): "
            "Decide whether one source may enter the workspace's memory.",
        ),
        (
            "admission.py:refresh_index",
            "Function `refresh_index` (backend/app/admission.py): "
            "Reload the index after a repository refresh.",
        ),
        (
            "admission.py:reconcile_versions",
            "Function `reconcile_versions` (backend/app/admission.py): "
            "Keep the stored version when an import is rejected.",
        ),
    ]


@pytest.mark.parametrize(
    "path",
    [
        "backend/tests/test_admission.py",
        "backend/tests/helpers.py",
        "backend/app/test_gate.py",
        "backend/app/gate_test.py",
    ],
)
def test_docstrings_in_test_files_are_skipped(path):
    source = '''
def test_a_rejected_file_keeps_its_old_version():
    """Refresh path: the gate runs before the stored version is deleted."""
'''

    assert extract_atomic_memories("test_admission.py", source, "repo_file", {"path": path}) == []


def test_docstrings_that_only_restate_the_name_are_skipped():
    source = '''
class AdmissionController:
    """The admission controller."""
'''

    assert (
        extract_atomic_memories(
            "admission.py", source, "repo_file", {"path": "backend/app/admission.py"}
        )
        == []
    )


def test_python_docstring_subjects_keep_the_existing_symbol_format():
    candidates = extract_atomic_memories(
        "admission.py",
        DOCSTRING_MODULE,
        "repo_file",
        {"path": "backend/app/admission.py"},
    )

    assert [subject for _, subject, _, _ in candidates] == [
        "admission.py:admissioncontroller",
        "admission.py:admissioncontroller.admit",
        "admission.py:refresh_index",
        "admission.py:reconcile_versions",
    ]


PASTED_CODE = """\
async def fetch(client):
    response = await client.get("/api/requisition", timeout=10_000)
    logger.error("checkout failed during retry")
    print(response.json())
    failed = client.post(url, timeout=10_000)
    if response.errors:
        raise RuntimeError("requisition failed")
"""


@pytest.mark.parametrize(
    "line",
    [
        "await client.get('/api/requisition', timeout=10_000)",
        "def handler(event):",
        "import requests",
        "print(response.json())",
        "foo(timeout=10_000)",
        'logger.error("checkout failed during retry")',
        "failed = client.post(url, timeout=10_000)",
        "if response.errors:",
    ],
)
def test_pasted_code_lines_never_become_incidents(line):
    candidates = extract_atomic_memories("SAP Google Doc", line, "doc", {})

    assert candidates == []


def test_pasted_code_blocks_produce_no_memories():
    assert extract_atomic_memories("SAP Google Doc", PASTED_CODE, "doc", {}) == []


def test_code_filter_keeps_a_real_incident_sentence():
    candidates = extract_atomic_memories(
        "SAP Google Doc",
        "The deploy failed because the database migration rolled back.",
        "doc",
        {},
    )

    assert [kind for kind, _, _, _ in candidates] == ["incident"]


def test_reextracting_pasted_code_retires_legacy_incident_memories(graph):
    ingestion = IngestionService(graph, HCAGAdapter(graph), AuditService())
    memory = CompanyMemoryService(graph)
    project_id = ingestion.create_project("SAP Google Doc")
    source_id = "drive:sap-google-doc"
    noise_lines = [f"logger.error('retry {index} failed', timeout=10_000)" for index in range(20)]
    legacy = [
        memory.create(
            project_id,
            "incident",
            f"retry {index}",
            line,
            [source_id],
            0.86,
            {"company": "", "project": project_id, "repo": "", "service": "", "person": ""},
        )
        for index, line in enumerate(noise_lines)
    ]

    result = ingestion.ingest_item(
        project_id, "doc", "SAP Google Doc", "\n".join(noise_lines), source_id=source_id
    )

    assert result["memory_units_created"] == 0
    assert all(memory.get(unit["id"])["is_latest"] == 0 for unit in legacy)
    assert not [unit for unit in memory.list(project_id, latest=True) if unit["type"] == "incident"]


@pytest.mark.parametrize(
    "sentence",
    [
        "Decision: set `HCAG_ACTIVATION=on` in production because full loads OOM.",
        "Always call `refresh_index()` after bulk imports.",
        "The requester(s) must attach a vendor quote before approval.",
        "All deploys must be approved; see https://wiki.example.com/page?id=deploy first.",
    ],
)
def test_code_filter_keeps_prose_with_inline_code_urls_and_plurals(sentence):
    assert extract_atomic_memories("Engineering handbook", sentence, "doc", {})
