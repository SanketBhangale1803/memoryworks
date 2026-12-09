"""HCAG activation loads only the sources a question activates."""

from app.audit import AuditService
from app.core.config import settings
from app.graph import activation
from app.graph.activation import HotSet
from app.hcag_adapter import HCAGAdapter
from app.ingestion import IngestionService

DOCS = {
    "docs/retries.md": "The inventory client retries failed reservations three times with jitter.",
    "docs/billing.md": "Invoices are generated nightly and emailed to the account owner.",
    "docs/deploy.md": "Deployments run from the main branch after the CI pipeline passes.",
    "docs/ownership.md": "The payments team owns the ledger service and its on-call rota.",
    "docs/cache.md": "Product pages are cached for five minutes in the edge cache.",
    "docs/search.md": "Search indexes product titles and descriptions every hour.",
}


def _project(graph):
    hcag = HCAGAdapter(graph)
    ingestion = IngestionService(graph, hcag, AuditService())
    project_id = ingestion.create_project("Shop")
    for path, text in DOCS.items():
        ingestion.ingest_item(project_id, "repo_file", path, text)
    return hcag, project_id


def test_activation_loads_only_activated_sources(graph):
    _, project_id = _project(graph)
    asked = []
    original = graph.chunks_for_items

    def spy(project, item_ids):
        asked.extend(item_ids)
        return original(project, item_ids)

    graph.chunks_for_items = spy
    activation.hot_set().clear()

    records, trace = activation.activate(
        graph, project_id, "how many times does the inventory client retry reservations"
    )

    assert any("retries failed reservations" in record["text"] for record in records)
    assert trace.candidates == len(records)
    assert asked, "the leaves come from chunks_for_items, not a project load"
    assert len(set(asked)) <= activation.SOURCE_LIMIT + activation.NEIGHBOUR_LIMIT


def test_retrieve_ranks_the_activated_candidates(graph):
    _, project_id = _project(graph)
    activation.hot_set().clear()

    ranked, trace = activation.retrieve(
        graph, project_id, "who owns the ledger service", limit=3, rerank=False
    )

    assert ranked
    assert "payments team owns the ledger" in ranked[0].text
    assert ranked[0].metadata["hcag_activation"]["candidates"] == trace.candidates


def test_on_mode_never_builds_the_full_project_load(graph, monkeypatch):
    hcag, project_id = _project(graph)
    activation.hot_set().clear()
    monkeypatch.setattr(settings, "hcag_activation", "on")

    def forbidden(*args, **kwargs):
        raise AssertionError("activation must not fall back to loading the project")

    monkeypatch.setattr(graph, "retrieve_context", forbidden)

    evidence = hcag.retrieve_context(project_id, "when do deployments run")

    assert any("Deployments run from the main branch" in item.text for item in evidence)


def test_shadow_mode_serves_the_full_load_and_logs_coverage(graph, monkeypatch, caplog):
    hcag, project_id = _project(graph)
    activation.hot_set().clear()
    monkeypatch.setattr(settings, "hcag_activation", "shadow")
    caplog.set_level("INFO", logger="app.hcag_adapter.adapter")

    evidence = hcag.retrieve_context(project_id, "how often is search indexed")

    assert evidence
    assert "hcag_shadow" in caplog.text
    assert '"candidate_recall"' in caplog.text


def test_shadow_failure_never_costs_the_answer(graph, monkeypatch):
    hcag, project_id = _project(graph)
    monkeypatch.setattr(settings, "hcag_activation", "shadow")

    def broken(*args, **kwargs):
        raise RuntimeError("activation is broken")

    monkeypatch.setattr(activation, "activate", broken)

    assert hcag.retrieve_context(project_id, "how long are product pages cached")


def test_hot_set_is_bounded_by_bytes_and_keyed_by_version():
    calls = []

    def fetch(ids):
        calls.append(list(ids))
        return [{"id": f"c-{item}", "item_id": item, "text": "x" * 1000} for item in ids]

    hot = HotSet(budget_bytes=4000)
    hot.load("p", "v1", ["a", "b"], fetch)
    _, hits = hot.load("p", "v1", ["a"], fetch)
    assert hits == 1 and calls == [["a", "b"]]

    hot.load("p", "v1", ["c", "d"], fetch)
    assert hot.used <= hot.budget, "older sources are evicted to stay inside the budget"

    _, hits = hot.load("p", "v2", ["c"], fetch)
    assert hits == 0, "a new project version never serves cached chunks"


def test_shadow_report_measures_candidate_recall():
    from app.graph.base import GraphEvidence

    full = [GraphEvidence(f"c{i}", "t", "repo_file", "f", "") for i in range(4)]
    trace = activation.ActivationTrace(
        windows=[],
        sources=[],
        neighbours=[],
        widened=False,
        recall_chunks=0,
        candidates=3,
        cache_hits=0,
        candidate_ids=["c0", "c1", "c9"],
    )

    report = activation.shadow_report(full, trace)

    assert report["candidate_recall"] == 0.5
    assert report["missed"] == ["c2", "c3"]
