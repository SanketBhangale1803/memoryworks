import json
import re
from types import SimpleNamespace

import pytest

from app.hcag_adapter import HCAGAdapter
from app.ingestion import IngestionService
from app.llm import providers
from app.memory.company import CompanyMemoryService
from app.retrieval import RetrievalService, reasoner, service

QUESTION = "What policy checks does the requisition policy engine run before a draft is created?"
CHECKS = (
    "cost-center budget caps",
    "spend thresholds",
    "duplicate-risk checks",
    "catalog compliance",
)
POLICY_FILE = "backend/policy.py"
POLICY_SOURCE = "file:policy"
MEMORY_TEXT = "The requisition policy engine checks each request before creating its draft."


@pytest.fixture
def policy_project(graph):
    hcag = HCAGAdapter(graph)
    ingestion = IngestionService(graph, hcag)
    project = ingestion.create_project("Requisition app")
    ingestion.ingest_item(
        project,
        "repo_file",
        POLICY_FILE,
        "def check_policy(request):\n"
        '    """The requisition policy engine runs cost-center budget caps, spend thresholds, '
        "duplicate-risk checks, and catalog compliance before a draft is created.\n"
        '    """\n'
        "    return validate(request)\n",
        source_id=POLICY_SOURCE,
        metadata={"path": POLICY_FILE},
    )
    return project, RetrievalService(hcag), ingestion, CompanyMemoryService(graph)


def _policy_memory(
    memory, project, subject="Requisition policy engine checks", content=MEMORY_TEXT
):
    return memory.create(project, "policy", subject, content, [POLICY_SOURCE], 0.98, {})


def _configure_model(monkeypatch, respond):
    model = SimpleNamespace(id="fixture", family="openai", label="Fixture", model="fixture")
    monkeypatch.setattr(service, "configured_model", lambda _provider=None: model)
    monkeypatch.setattr(providers, "configured_model", lambda _provider=None: model)
    prompts = []

    def call(_model, prompt, _timeout):
        prompts.append(prompt)
        return respond(prompt)

    monkeypatch.setattr(providers, "_openai_compatible", call)
    return prompts


def _sources(prompt):
    parts = re.split(r"(?m)^\[S(\d+)\] (.+?) \([^\n]+\)\n", prompt)[1:]
    return [
        (int(index), title, text)
        for index, title, text in zip(parts[0::3], parts[1::3], parts[2::3], strict=True)
    ]


def _explain_checks(prompt):
    sources = _sources(prompt)
    chunk = next(
        index
        for index, title, text in sources
        if title == POLICY_FILE and all(check in text for check in CHECKS)
    )
    memory = next(index for index, _, text in sources if text.strip() == MEMORY_TEXT)
    return json.dumps(
        {
            "answer": f"Before creating a draft, the engine runs {', '.join(CHECKS)}. [S{chunk}] [S{memory}]",
            "used_sources": [chunk, memory],
        }
    )


def test_policy_explanation_cites_the_source_chunk_and_matched_memory(policy_project, monkeypatch):
    project, retrieval, _, memory = policy_project
    _policy_memory(
        memory, project, content="The requisition policy engine previously checked after saving."
    )
    used = _policy_memory(memory, project)
    subject = "Requisition policy engine reporting"
    _policy_memory(memory, project, subject, "The old report used an archived spreadsheet.")
    unused = _policy_memory(
        memory, project, subject, "The requisition policy engine logs each result."
    )
    prompts = _configure_model(monkeypatch, _explain_checks)

    result = retrieval.ask(project, QUESTION)

    assert len(prompts) == 1 and prompts[0].startswith(providers.UNTRUSTED_EVIDENCE_RULE)
    assert all(check in result["answer"] for check in CHECKS)
    assert f"[{POLICY_FILE}]" in result["answer"] and "**Policy:**" not in result["answer"]
    assert any(
        item["chunk_id"] != used["id"] and item["source_title"] == POLICY_FILE
        for item in result["evidence"]
    )
    assert {item["id"] for item in result["memory_units"]} == {used["id"]}
    assert "**What changed**" in result["answer"]
    assert "previously checked after saving" in result["answer"]
    assert "archived spreadsheet" not in result["answer"]
    assert {item["from_memory_id"] for item in result["updates"]} == {used["id"]}
    assert unused["id"] != used["id"]


def test_single_fact_ownership_uses_memory_without_synthesis(policy_project, monkeypatch):
    project, retrieval, _, memory = policy_project
    memory.create(
        project,
        "ownership",
        "Requisition policy engine",
        "The Procurement Platform team owns the requisition policy engine.",
        [POLICY_SOURCE],
        0.99,
        {},
    )
    prompts = _configure_model(monkeypatch, lambda _prompt: pytest.fail("single-fact model call"))

    result = retrieval.ask(project, "Who owns the requisition policy engine?")

    assert "Procurement Platform team" in result["answer"]
    assert f"[{POLICY_FILE}]" in result["answer"]
    assert not prompts


@pytest.mark.parametrize("draft", ["Uncited explanation.", "Unknown citation. [S99]"])
def test_invalid_synthesis_falls_back_to_the_matching_memory_list(
    policy_project, monkeypatch, draft
):
    project, retrieval, _, memory = policy_project
    used = _policy_memory(memory, project)
    prompts = _configure_model(
        monkeypatch, lambda _: json.dumps({"answer": draft, "used_sources": [1]})
    )

    result = retrieval.ask(project, QUESTION)

    assert prompts
    assert f"**Policy:** {MEMORY_TEXT} [{POLICY_FILE}]" in result["answer"]
    assert draft not in result["answer"]
    assert used["id"] in {item["id"] for item in result["memory_units"]}
    assert {item["source_title"] for item in result["evidence"]} == {POLICY_FILE}


def test_explanation_without_configured_model_uses_memory_list(policy_project):
    project, retrieval, _, memory = policy_project
    _policy_memory(memory, project)

    result = retrieval.ask(project, QUESTION, model_provider="none")

    assert f"**Policy:** {MEMORY_TEXT} [{POLICY_FILE}]" in result["answer"]


def test_unrelated_source_is_filtered_before_synthesis(policy_project, monkeypatch):
    project, retrieval, ingestion, memory = policy_project
    _policy_memory(memory, project)
    ingestion.ingest_item(
        project,
        "doc",
        "Cover letter",
        "My draft must pass the policy checks before I send my cover letter.",
        source_id="doc:cover-letter",
    )
    noisy = memory.create(
        project,
        "fact",
        "Requisition policy engine correspondence",
        "The requisition policy engine says to send my cover letter after the checks pass.",
        ["doc:cover-letter"],
        1.0,
        {},
    )
    prompts = _configure_model(monkeypatch, _explain_checks)

    result = retrieval.ask(project, QUESTION)

    assert prompts and "cover letter" not in prompts[0].casefold()
    assert all(check in result["answer"] for check in CHECKS)
    assert noisy["id"] not in {item["id"] for item in result["memory_units"]}
    assert {item["source_title"] for item in result["evidence"]} == {POLICY_FILE}


def test_source_only_citation_does_not_attribute_uncited_memory(policy_project, monkeypatch):
    project, retrieval, _, memory = policy_project
    _policy_memory(
        memory, project, content="The requisition policy engine previously checked after saving."
    )
    _policy_memory(memory, project)

    def answer(prompt):
        sources = _sources(prompt)
        chunk = next(index for index, _, text in sources if all(check in text for check in CHECKS))
        memory_index = next(index for index, _, text in sources if text.strip() == MEMORY_TEXT)
        # The model also declares the memory, but never actually cites it inline.
        return json.dumps(
            {
                "answer": f"The engine runs {', '.join(CHECKS)}. [S{chunk}]",
                "used_sources": [chunk, memory_index],
            }
        )

    _configure_model(monkeypatch, answer)

    result = retrieval.ask(project, QUESTION)

    assert all(check in result["answer"] for check in CHECKS)
    assert result["memory_units"] == []
    assert result["updates"] == []
    assert "**What changed**" not in result["answer"]


def test_streamed_explanation_uses_the_same_untrusted_evidence_rule(policy_project, monkeypatch):
    project, retrieval, _, memory = policy_project
    _policy_memory(memory, project)
    _configure_model(monkeypatch, lambda _: pytest.fail("JSON synthesis for the streamed answer"))
    prompts = []
    events = []

    def stream(prompt, _provider, *, on_text, on_reasoning):
        prompts.append(prompt)
        draft = json.loads(_explain_checks(prompt))["answer"]
        on_text(draft)
        return draft, SimpleNamespace(id="fixture")

    monkeypatch.setattr(reasoner, "stream_text", stream)

    result = retrieval.ask(
        project, QUESTION, on_event=lambda kind, data: events.append((kind, data))
    )

    assert len(prompts) == 1 and prompts[0].startswith(providers.UNTRUSTED_EVIDENCE_RULE)
    assert all(check in result["answer"] for check in CHECKS)
    assert f"[{POLICY_FILE}]" in result["answer"]
    assert any(kind == "text" for kind, _ in events)
