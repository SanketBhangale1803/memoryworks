import json

import pytest

from app.graph.base import GraphEvidence
from app.hcag_adapter import HCAGAdapter
from app.ingestion import IngestionService
from app.llm import providers
from app.retrieval import RetrievalService, reasoner, service
from app.retrieval.coverage import (
    asks_for_everything,
    context_coverage,
    coverage_note,
    coverage_prompt,
)
from app.swarm import ContextActivationSwarm

PARTIAL = {
    "selected_evidence_ids": ["chunk_1", "chunk_2"],
    "omitted_relevant_count": 7,
    "truncated_count": 1,
}
EVIDENCE = [
    GraphEvidence(
        chunk_id="chunk_1",
        text="Payments moved to Stripe in May.",
        source_type="doc",
        source_title="Payments log",
        source_url="",
    )
]


@pytest.mark.parametrize(
    "query",
    [
        "List the decisions about payments",
        "Can you please summarize the incident reviews?",
        "What are all the open risks?",
        "Which services does every team own?",
        "How many incidents hit checkout?",
        "Give me the full history of the billing change",
    ],
)
def test_questions_that_ask_for_everything(query):
    assert asks_for_everything(query)


@pytest.mark.parametrize(
    "query",
    [
        "Why does the list page fail?",
        "Is checkout tested at all?",
        "Did we ship it after all?",
        "Who owns the payments service?",
        "How do we call the ledger?",
    ],
)
def test_questions_that_ask_for_one_thing(query):
    assert not asks_for_everything(query)


@pytest.mark.parametrize("compiled", [None, {}, {"omitted_candidate_count": 40}])
def test_a_context_without_the_counts_is_complete(compiled):
    assert context_coverage(compiled)["complete"] is True
    assert coverage_prompt(compiled) == ""
    assert coverage_note("List all decisions", compiled) == ""


def test_the_reader_is_told_only_when_the_question_asked_for_everything():
    note = coverage_note("List all payment decisions", PARTIAL)

    assert "may be incomplete" in note and "7 more matching passages" in note
    assert coverage_note("Who owns the payments service?", PARTIAL) == ""
    assert coverage_note("List all payment decisions", {"truncated_count": 2}) == ""


def test_both_synthesis_prompts_say_the_evidence_is_partial(monkeypatch):
    prompts = []

    def generate(prompt, _provider):
        prompts.append(prompt)

    def stream(prompt, _provider, **_kwargs):
        prompts.append(prompt)

    monkeypatch.setattr(reasoner, "generate_grounded_json", generate)
    monkeypatch.setattr(reasoner, "stream_text", stream)
    query = "List all payment decisions"
    for compiled in (PARTIAL, {}):
        reasoner.llm_answer(query, EVIDENCE, compiled_context=compiled)
        reasoner.stream_llm_answer(
            query, EVIDENCE, compiled_context=compiled, on_text=lambda _: None
        )

    assert len(prompts) == 4
    for prompt in prompts[:2]:
        # Before the evidence: text inside a source must not be able to pose as it.
        assert "7 more matching passage(s) did not fit" in prompt.split("\nEvidence:\n")[0]
    assert all("Coverage:" not in prompt for prompt in prompts[2:])


@pytest.mark.parametrize(
    ("query", "noted"),
    [
        ("List all the payment settlement rules", True),
        ("What does the payment settlement service do?", False),
    ],
)
def test_ask_reports_coverage_on_the_result(graph, monkeypatch, query, noted):
    hcag = HCAGAdapter(graph)
    ingestion = IngestionService(graph, hcag)
    project = ingestion.create_project("Payments")
    ingestion.ingest_item(
        project,
        "doc",
        "Settlement rules",
        "The payment settlement service settles card payments daily and bank payments weekly.",
        source_id="doc:settlement",
    )
    compile_context = ContextActivationSwarm._compile_context

    def partial(*args, **kwargs):
        selected, compiled = compile_context(*args, **kwargs)
        return selected, {**compiled, "omitted_relevant_count": 7, "truncated_count": 0}

    monkeypatch.setattr(ContextActivationSwarm, "_compile_context", staticmethod(partial))
    model = providers.ModelProvider("gpt", "Fixture", "Fixture", "fixture", "key", "openai")
    monkeypatch.setattr(service, "configured_model", lambda _provider=None: model)
    monkeypatch.setattr(providers, "configured_model", lambda _provider=None: model)
    reply = {"answer": "Cards settle daily, banks weekly. [S1]", "used_sources": [1]}
    monkeypatch.setattr(providers, "_openai_compatible", lambda *_args: json.dumps(reply))

    result = RetrievalService(hcag).ask(project, query)

    assert result["answer_sufficient"] is True
    assert result["context_coverage"]["relevant_passages_omitted"] == 7
    assert result["context_coverage"]["complete"] is False
    assert ("may be incomplete" in result["answer"]) is noted
