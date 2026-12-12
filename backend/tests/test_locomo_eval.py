import pytest

pytest.importorskip("nltk")
from evals.locomo_eval import score, summary  # noqa: E402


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
