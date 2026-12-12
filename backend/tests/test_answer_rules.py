from types import SimpleNamespace

from app.graph.base import GraphEvidence
from app.retrieval import reasoner

EVIDENCE = [
    GraphEvidence(
        chunk_id="chunk_1",
        text="Session 3, 8 May 2023. Caroline: I went to the support group yesterday.",
        source_type="conversation",
        source_title="Caroline and Melanie",
        source_url="",
    )
]


def test_json_synthesis_resolves_time_attribution_premises_and_judgements(monkeypatch):
    seen = {}

    def generate(prompt, provider):
        seen["prompt"] = prompt
        return {"answer": "7 May 2023 [S1].", "used_sources": [1]}, SimpleNamespace(id="test")

    monkeypatch.setattr(reasoner, "generate_grounded_json", generate)
    result = reasoner.llm_answer("When did Caroline go to the support group?", EVIDENCE)

    assert result["answer"] == "7 May 2023 [Caroline and Melanie]."
    assert result["supporting_chunk_ids"] == ["chunk_1"]
    assert reasoner.ANSWER_RULES in seen["prompt"]
    assert "Do not infer missing facts" not in seen["prompt"]


def test_streamed_synthesis_uses_the_same_answer_rules(monkeypatch):
    seen = {}

    def stream(prompt, provider, *, on_text, on_reasoning=None):
        seen["prompt"] = prompt
        on_text("7 May 2023 [S1].")
        return "7 May 2023 [S1].", SimpleNamespace(id="test")

    monkeypatch.setattr(reasoner, "stream_text", stream)
    result = reasoner.stream_llm_answer(
        "When did Caroline go to the support group?", EVIDENCE, on_text=lambda _: None
    )

    assert result["sufficient"] is True
    assert reasoner.ANSWER_RULES in seen["prompt"]
    for rule in ("relative time", "actually said or did", "premise", "inference"):
        assert rule in reasoner.ANSWER_RULES


def test_inline_citations_are_mapped_even_when_used_sources_is_missing(monkeypatch):
    def generate(prompt, provider):
        return {"answer": "7 May 2023 [S1]. Also [S9].", "used_sources": []}, SimpleNamespace(
            id="test"
        )

    monkeypatch.setattr(reasoner, "generate_grounded_json", generate)
    result = reasoner.llm_answer("When did Caroline go to the support group?", EVIDENCE)

    assert result["answer"] == "7 May 2023 [Caroline and Melanie]. Also."
    assert result["supporting_chunk_ids"] == ["chunk_1"]
    assert result["sufficient"] is True


def test_possessive_names_still_find_their_subject_in_the_evidence():
    from app.retrieval.conversation import evidence_names_subject

    assert evidence_names_subject(
        "What are Melanie's pets' names?", ["Melanie: My dog Oliver knocked over a plant."]
    )


def test_a_reply_without_words_is_no_answer(monkeypatch):
    def generate(prompt, provider):
        return {"answer": ": [S1]", "used_sources": [1]}, SimpleNamespace(id="test")

    monkeypatch.setattr(reasoner, "generate_grounded_json", generate)

    assert reasoner.llm_answer("Who supports Caroline?", EVIDENCE) is None
