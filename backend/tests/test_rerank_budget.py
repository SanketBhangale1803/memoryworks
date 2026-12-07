"""The cross-encoder runs once per question, not once per query rewrite.

On the production CPU, reranking 48 candidates takes ~7s. The planner turns a
question into up to four rewrites, and reranking each of them took a
2,639-chunk repository to 28s, past the 15s retrieval timeout, so workspace
answers silently dropped that repository (2026-12-02 to 2026-12-07).
"""

from __future__ import annotations

from app.audit import AuditService
from app.hcag_adapter import HCAGAdapter
from app.ingestion import IngestionService
from app.retrieval.universal import plan_query


def test_only_the_question_as_asked_is_reranked(graph, monkeypatch):
    hcag = HCAGAdapter(graph)
    project_id = IngestionService(graph, hcag, AuditService()).create_project("Rerank budget")
    question = "What changed in our systems this week?"
    assert len(plan_query(question).retrieval_queries) > 1

    calls: list[tuple[str, bool]] = []
    original = graph.retrieve_context

    def spy(project, query, service_name=None, limit=12, *, rerank=True):
        calls.append((query, rerank))
        return original(project, query, service_name, limit, rerank=rerank)

    monkeypatch.setattr(graph, "retrieve_context", spy)
    hcag.retrieve_context(project_id, question)

    reranked = [query for query, rerank in calls if rerank]
    assert len(calls) > 1
    assert reranked == [calls[0][0]]
