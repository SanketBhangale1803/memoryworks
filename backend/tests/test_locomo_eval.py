import pytest

pytest.importorskip("nltk")
from evals.locomo_eval import configure_embeddings, diagnose_misses, score, summary  # noqa: E402


def test_local_embeddings_fail_closed_and_hash_is_still_available(monkeypatch):
    from app.core.config import settings
    from app.retrieval import semantic

    monkeypatch.setattr(settings, "runbook_embedding_provider", "deterministic")
    monkeypatch.setattr(settings, "runbook_embedding_model", "unused")
    monkeypatch.setattr(semantic, "FastEmbedProvider", semantic.DeterministicProvider)
    try:
        assert not configure_embeddings("hash").semantic
        with pytest.raises(RuntimeError, match="Refusing hash fallback"):
            configure_embeddings("unavailable")
        assert settings.runbook_embedding_model == "unavailable"
    finally:
        semantic.get_semantic_provider.cache_clear()


def test_official_scoring_rules():
    assert score(4, "The paintings, and a dog!", "paint dog") == 1
    assert score(1, "blue, trees", "tree, red") == 0.5
    assert score(2, "April", "April 2024") == pytest.approx(2 / 3)
    assert score(3, "green", "green; explanation") == 1
    assert score(5, "Not mentioned.", "") == 1
    assert score(5, "I think blue", "") == 0


def test_macro_averages_categories_and_recall_excludes_unlabelled():
    hit = {"f1": 1, "category": 1, "latency_ms": 12, "recall": None}
    report = summary([hit, hit, {**hit, "category": 4, "f1": 0, "latency_ms": 100, "recall": 0.5}])
    assert report["macro_f1"] == 50
    assert report["overall_f1"] == pytest.approx(66.667)
    assert report["recall_at_k"] == 50
    assert report["category_recall_at_k"] == {1: None, 4: 50}
    assert (report["p50_ms"], report["p95_ms"]) == (12, 100)


def test_diagnostics_count_turns_once_and_disambiguate_missing_sessions_and_lists():
    row = {
        "sample": "x",
        "category": 1,
        "question": "Which instruments has Ari played?",
        "gold": "clarinet, violin",
        "evidence": ["a", "b", "b", "c", "invalid"],
        "retrieved": ["a"],
    }
    turns = {
        "b": ("s1", {"speaker": "Ari", "text": "I play violin."}),
        "c": ("s2", {"speaker": "Ari", "text": "I joined a band."}),
    }
    misses = diagnose_misses(row, turns, {"s1"}, {"b": 6})
    assert [m["bucket"] for m in misses] == ["partial_list", "inactive", "invalid_id"]
    assert misses[0]["rank"] == 6
    row["retrieved"] = []
    row["evidence"] = ["b", "c"]
    misses = diagnose_misses(row, turns, {"s1", "s2"}, {})
    assert [m["bucket"] for m in misses] == ["rank", "vocabulary"]
    assert misses[0]["shared"] == ["play"]
    row.update(misses=misses, f1=0, recall=0, latency_ms=5, indexed_tokens=300)
    report = summary([row, row])
    assert report["misses"][1] == {"rank": 2, "vocabulary": 2}
    assert report["indexed_tokens"] == 300
