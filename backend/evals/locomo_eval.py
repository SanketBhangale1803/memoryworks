"""Run LoCoMo through the normal ingestion, activation and ask paths.

Install the optional nltk package, download snap-research/locomo's
data/locomo10.json outside the checkout, then run from backend:
python evals/locomo_eval.py /tmp/locomo10.json --out /tmp/results.json

For a cached FastEmbed model, set ORGMEMORY_EMBEDDING_CACHE_DIR and pass
--embeddings BAAI/bge-small-en-v1.5. The reranker and LLM stay disabled.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import string
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from functools import lru_cache
from pathlib import Path
from statistics import mean
from unittest.mock import patch

from nltk.stem import PorterStemmer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
STEMMER = PorterStemmer()
PUNCTUATION = str.maketrans("", "", string.punctuation)


@lru_cache(maxsize=32768)
def stem(word: str) -> str:
    return STEMMER.stem(word)


def tokens(text: str) -> Counter:
    cleaned = text.lower().translate(PUNCTUATION)
    return Counter(stem(w) for w in re.sub(r"\b(a|an|the|and)\b", " ", cleaned).split())


def token_f1(prediction: str, reference: str) -> float:
    actual, expected = tokens(prediction), tokens(reference)
    common = (actual & expected).total()
    return 2 * common / (actual.total() + expected.total()) if common else 0.0


def score(category: int, prediction: str, reference: str) -> float:
    """Match snap-research/locomo task_eval/evaluation.py, including list matching."""
    if category == 5:
        return float(
            any(s in prediction.lower() for s in ("no information available", "not mentioned"))
        )
    if category == 1:
        return mean(
            max(token_f1(part, expected) for part in prediction.split(","))
            for expected in reference.split(",")
        )
    if category == 3:
        reference = reference.split(";")[0]
    return token_f1(prediction, reference)


def ingest(ingestion, project: str, conversation: dict) -> dict:
    line_ids = {}
    for name, turns in conversation.items():
        if not re.fullmatch(r"session_\d+", name):
            continue
        date_time = conversation[name + "_date_time"]
        ids = [turn["dia_id"] for turn in turns]
        lines = [date_time]
        for turn in turns:
            text = turn["text"]
            if caption := turn.get("blip_caption"):
                text += f" [Image: {caption}]"
            lines.append(f"{turn['speaker']}: {' '.join(text.split())}")
        ingestion.ingest_item(
            project,
            "document",
            name.replace("_", " ").title(),
            "\n".join(lines),
            source_id=name,
            metadata={"transcript": {"date_time": date_time, "dia_ids": ids}},
        )
        line_ids[name] = ["", *ids]
    return line_ids


def diagnose_misses(row, turns, active_sessions, ranks):
    """Classify each missing turn once, after ask. Neither gold nor labels reach retrieval."""
    from app.graph.dialogue import _STOP, _WORDS

    expected = set(row["evidence"])
    retrieved = set(row["retrieved"])
    if not expected - retrieved:
        return []
    partial = bool(expected & retrieved)
    # A partial evidence set alone could be a chain of reasoning. Look for
    # enumeration in the answer before its explanation, or a list/count request.
    answer = re.split(r";|\b(?:because|since|but|so)\b", row["gold"], flags=re.I)[0].strip(" ,")
    enumeration = re.search(r",|\band\b", answer, re.I) and not re.match(
        r"(?:yes|no)\b", answer, re.I
    )
    list_answer = enumeration or re.search(r"\b(?:how many|list)\b", row["question"], re.I)

    def terms(text):
        words = (word.lower().removesuffix("'s") for word in _WORDS.findall(text))
        return {stem(word) for word in words if len(word) > 2 and word not in _STOP}

    topics = terms(row["question"])
    misses = []
    for dia in sorted(expected - retrieved):
        if dia not in turns:
            misses.append({"dia_id": dia, "bucket": "invalid_id"})
            continue
        session, turn = turns[dia]
        text = turn["text"] + " " + (turn.get("blip_caption") or "")
        shared = (topics - terms(turn["speaker"])) & terms(text)
        if session not in active_sessions:
            bucket = "inactive"
        elif partial and list_answer:
            bucket = "partial_list"
        elif not shared:
            bucket = "vocabulary"
        else:
            bucket = "rank"
        misses.append(
            {"dia_id": dia, "bucket": bucket, "rank": ranks.get(dia), "shared": sorted(shared)}
        )
    return misses


def configure_embeddings(name: str):
    from app.core.config import settings
    from app.retrieval.semantic import get_reranker, get_semantic_provider

    settings.runbook_embedding_provider = "deterministic" if name == "hash" else "fastembed"
    if name != "hash":
        settings.runbook_embedding_model = name
    get_reranker.cache_clear()
    get_semantic_provider.cache_clear()
    provider = get_semantic_provider()
    if name != "hash" and not provider.semantic:
        raise RuntimeError(f"Local FastEmbed model {name} unavailable. Refusing hash fallback.")
    return provider


def evaluate(sample: dict, k: int, embeddings: str = "hash") -> list[dict]:
    from app.core.config import settings
    from app.graph import activation
    from app.graph.memory_graph import InMemoryGraphStore, set_graph_store
    from app.hcag_adapter import HCAGAdapter
    from app.ingestion import IngestionService
    from app.retrieval import RetrievalService
    from evals.briefing_eval import _hermetic

    with tempfile.TemporaryDirectory(prefix="conversation-eval-") as folder:
        _hermetic(Path(folder))
        provider = configure_embeddings(embeddings)
        settings.hcag_activation = "on"
        graph = InMemoryGraphStore()
        set_graph_store(graph)
        activation.hot_set().clear()
        hcag = HCAGAdapter(graph)
        ingestion = IngestionService(graph, hcag)
        project = ingestion.create_project(sample["sample_id"])
        line_ids = ingest(ingestion, project, sample["conversation"])
        turns = {
            turn["dia_id"]: (name, turn)
            for name in line_ids
            for turn in sample["conversation"][name]
        }
        passages = {}
        sessions = {}
        items = {}
        indexed_tokens = 0
        for chunk in graph.vertices["KnowledgeChunk"].values():
            meta = json.loads(chunk["metadata_json"])
            sessions[chunk["id"]] = meta["source_id"]
            items[meta["source_id"]] = chunk["item_id"]
            indexed_tokens += meta["token_count"]
            # Legacy document chunks have line ranges but no turn metadata.
            ids = line_ids[meta["source_id"]][meta["line_start"] - 1 : meta["line_end"]]
            passages[chunk["id"]] = meta.get("dia_ids", ids)
        service = RetrievalService(hcag)
        activate = activation.activate
        activated = set()

        def observe(*args, **kwargs):
            candidates, trace = activate(*args, **kwargs)
            activated.update(trace.candidate_ids)
            return candidates, trace

        rows = []
        for qa in sample["qa"]:
            activated.clear()
            with patch.object(activation, "activate", observe):
                started = time.perf_counter()
                result = service.ask(project, qa["question"], scope="project")
                elapsed = (time.perf_counter() - started) * 1000
            trace = result.get("retrieval_trace", {})
            swarm = trace.get("plan", {}).get("context_activation_swarm", {})
            compiled = swarm.get("compiled_context", {})
            chunks = compiled.get("selected_evidence_ids") or trace.get("retrieved_chunk_ids", [])
            found = {dia for chunk in chunks[:k] for dia in passages.get(chunk, []) if dia}
            expected = set(re.findall(r"D\d+:\d+", " ".join(qa["evidence"])))
            prediction = result["answer"]
            gold = str(qa.get("answer", ""))
            category = qa["category"]
            f1 = score(category, prediction, gold)
            rows.append(
                {
                    "sample": sample["sample_id"],
                    "indexed_tokens": indexed_tokens,
                    "question": qa["question"],
                    "category": category,
                    "gold": gold if category != 5 else "abstain",
                    "prediction": prediction,
                    "kind": result["answer_kind"],
                    "f1": f1,
                    "sufficient": result["answer_sufficient"],
                    "latency_ms": round(elapsed, 2),
                    "evidence": sorted(expected),
                    "retrieved": sorted(found),
                    "recall": len(found & expected) / len(expected) if expected else None,
                }
            )
            if category in (1, 3):
                ranks = {}
                for rank, chunk in enumerate(chunks, 1):
                    for dia in passages.get(chunk, []):
                        ranks.setdefault(dia, rank)
                active_sessions = {sessions[c] for c in activated if c in sessions}
                rows[-1]["misses"] = diagnose_misses(rows[-1], turns, active_sessions, ranks)
                if provider.semantic and rows[-1]["misses"]:
                    # Counterfactual after timing and scoring, never fed back into ask.
                    vector = provider.embed_query(qa["question"])
                    sources = graph.activate_sources(
                        project, vector, [], windows=[], limit=activation.SOURCE_LIMIT
                    )
                    dense = graph.nearest_chunks(project, vector, limit=activation.RECALL_LIMIT)
                    for miss in rows[-1]["misses"]:
                        dia = miss["dia_id"]
                        if dia in turns:
                            item = items.get(turns[dia][0])
                            miss["vector_source_rank"] = next(
                                (i for i, (sid, _) in enumerate(sources, 1) if sid == item), None
                            )
                            miss["vector_chunk_rank"] = next(
                                (i for i, c in enumerate(dense, 1) if dia in passages[c["id"]]),
                                None,
                            )
        print(sample["sample_id"], summary(rows), flush=True)
        return rows


def summary(rows: list[dict]) -> dict:
    categories = sorted({row["category"] for row in rows})
    scores = {cat: mean(r["f1"] for r in rows if r["category"] == cat) for cat in categories}
    latencies = sorted(row["latency_ms"] for row in rows)
    recalls = [r["recall"] for r in rows if r["recall"] is not None]
    category_recall = {}
    for cat in categories:
        values = [r["recall"] for r in rows if r["category"] == cat and r["recall"] is not None]
        category_recall[cat] = round(100 * mean(values), 3) if values else None
    abstentions = [
        not r["sufficient"] and r["kind"] != "clarification" for r in rows if r["category"] == 5
    ]
    return {
        "n": len(rows),
        "indexed_tokens": sum({r.get("sample"): r.get("indexed_tokens", 0) for r in rows}.values()),
        "misses": {
            cat: dict(
                Counter(
                    m["bucket"] for r in rows if r["category"] == cat for m in r.get("misses", [])
                )
            )
            for cat in (1, 3)
        },
        "category_f1": {cat: round(100 * value, 3) for cat, value in scores.items()},
        "macro_f1": round(100 * mean(scores.values()), 3),
        "overall_f1": round(100 * mean(r["f1"] for r in rows), 3),
        "adversarial_insufficient_pct": round(100 * mean(abstentions), 3) if abstentions else None,
        "recall_at_k": round(100 * mean(recalls), 3) if recalls else None,
        "category_recall_at_k": category_recall,
        "p50_ms": latencies[math.ceil(0.50 * len(rows)) - 1],
        "p95_ms": latencies[math.ceil(0.95 * len(rows)) - 1],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path, nargs="?", default=Path("/tmp/locomo10.json"))
    parser.add_argument("--conversations", type=int, help="First N conversations")
    parser.add_argument("--limit", type=int, help="Maximum total questions")
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument(
        "--embeddings", default="hash", help="hash or a cached FastEmbed model name"
    )
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if any(v is not None and v < 1 for v in (args.conversations, args.limit, args.k, args.workers)):
        parser.error("counts must be positive")
    samples = json.loads(args.dataset.read_text())[: args.conversations]
    remaining = args.limit
    for sample in samples:
        if remaining is not None:
            sample["qa"] = sample["qa"][:remaining]
            remaining -= len(sample["qa"])
    samples = [s for s in samples if s["qa"]]
    if not samples:
        parser.error("no questions selected")
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        batches = pool.map(
            evaluate, samples, [args.k] * len(samples), [args.embeddings] * len(samples)
        )
        rows = [r for batch in batches for r in batch]
    report = {"k": args.k, "embeddings": args.embeddings, **summary(rows)}
    print(json.dumps(report))
    if args.out:
        args.out.write_text(json.dumps({**report, "rows": rows}, indent=2))


if __name__ == "__main__":
    main()
