"""Compare HCAG activation with the full project load on the same questions.

Ingests the briefing eval's documents plus deterministic distractor sources (so
activation has to choose among many, as in a real repository), then asks every
case's task through HCAGAdapter.retrieve_context twice: HCAG_ACTIVATION=off
(load the whole project) and =on (load only activated sources). A case passes
when each of its must_surface sources appears in the returned evidence.

Usage: python evals/activation_eval.py [--distractors 400] [--semantic]
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from briefing_eval import _hermetic  # noqa: E402

from app.core.config import settings  # noqa: E402

SERVICES = [
    "catalog",
    "search",
    "checkout",
    "shipping",
    "notifications",
    "auth",
    "reporting",
    "media",
    "pricing",
    "reviews",
    "loyalty",
    "admin",
]
TOPICS = [
    "caches responses for {n} minutes before refreshing them from the database",
    "exports a nightly CSV report to the analytics bucket at {n}:00 UTC",
    "logs every request with a correlation id and samples {n}% of traces",
    "renders templates with the shared design tokens and a {n}px grid",
    "is owned by the {team} team, who run its weekly release on Tuesdays",
    "stores uploads in object storage with a {n}-day lifecycle rule",
    "validates input with JSON schema and rejects payloads over {n} KB",
    "runs database migrations before the container reports healthy",
    "paginates list endpoints at {n} items with an opaque cursor",
    "translates user-facing strings into {n} locales from the CMS",
]
TEAMS = ["platform", "growth", "core", "data", "mobile", "web"]


def distractors(count: int, seed: int = 7) -> list[dict]:
    rng = random.Random(seed)
    docs = []
    for index in range(count):
        service = rng.choice(SERVICES)
        lines = [
            f"The {service} service "
            + rng.choice(TOPICS).format(n=rng.randint(2, 90), team=rng.choice(TEAMS))
            + "."
            for _ in range(rng.randint(2, 6))
        ]
        docs.append(
            {
                "source_id": f"doc:filler-{index:04d}",
                "source_type": "document",
                "title": f"{service} notes {index}",
                "content": "\n\n".join(lines),
            }
        )
    return docs


def run(cases_path: Path, distractor_count: int) -> dict:
    from app.api.routes import graph
    from app.audit import AuditService
    from app.graph import activation
    from app.hcag_adapter import HCAGAdapter
    from app.ingestion import IngestionService

    spec = json.loads(cases_path.read_text())
    hcag = HCAGAdapter(graph)
    ingestion = IngestionService(graph, hcag, AuditService())
    project_id = ingestion.create_project(spec.get("company", "Eval company"))
    documents = [*spec["documents"], *distractors(distractor_count)]
    for doc in documents:
        ingestion.ingest_item(
            project_id, doc["source_type"], doc["title"], doc["content"], source_id=doc["source_id"]
        )
    chunk_count = len(graph.list_nodes(project_id, "KnowledgeChunk", 1_000_000))

    results = []
    for case in spec["cases"]:
        wanted = list(case.get("must_surface") or [])
        if not wanted:
            continue
        row = {"id": case["id"], "task": case["task"], "must_surface": wanted}
        for mode in ("off", "on"):
            settings.hcag_activation = mode
            activation.hot_set().clear()
            started = time.perf_counter()
            evidence = hcag.retrieve_context(project_id, case["task"])
            elapsed = int((time.perf_counter() - started) * 1000)
            order = [_source_id(item) for item in evidence]
            ranks = [order.index(source) + 1 if source in order else None for source in wanted]
            row[mode] = {
                "found": all(rank is not None for rank in ranks),
                "ranks": ranks,
                "reciprocal_rank": max((1 / r for r in ranks if r), default=0.0),
                "candidates": (
                    (evidence[0].metadata.get("hcag_activation") or {}).get("candidates")
                    if evidence
                    else 0
                ),
                "ms": elapsed,
            }
        results.append(row)
    settings.hcag_activation = "off"
    return {
        "documents": len(documents),
        "chunks": chunk_count,
        "cases": results,
        "summary": {mode: _summary(results, mode) for mode in ("off", "on")},
    }


def _source_id(item) -> str:
    metadata = item.metadata or {}
    return str(metadata.get("source_id") or metadata.get("item_source_id") or "")


def _summary(results: list[dict], mode: str) -> dict:
    rows = [row[mode] for row in results]
    if not rows:
        return {}
    candidates = [row["candidates"] for row in rows if row["candidates"]]
    return {
        "recall": round(sum(row["found"] for row in rows) / len(rows), 3),
        "mrr": round(sum(row["reciprocal_rank"] for row in rows) / len(rows), 3),
        "avg_candidates": round(sum(candidates) / len(candidates)) if candidates else None,
        "avg_ms": round(sum(row["ms"] for row in rows) / len(rows)),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--cases", type=Path, default=Path(__file__).with_name("briefing_cases.json")
    )
    parser.add_argument("--distractors", type=int, default=400)
    parser.add_argument("--semantic", action="store_true")
    parser.add_argument("--json", type=Path)
    parser.add_argument(
        "--max-recall-drop",
        type=float,
        default=None,
        help="Exit 1 if activation's recall is more than this below the full load's.",
    )
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="orgmemory-activation-eval-") as tmp:
        _hermetic(Path(tmp), semantic=args.semantic)
        report = run(args.cases, args.distractors)

    print(f"{report['documents']} documents, {report['chunks']} chunks")
    for row in report["cases"]:
        print(
            f"  {row['id']:<30} off={'PASS' if row['off']['found'] else 'MISS'} "
            f"{row['off']['ranks']}  on={'PASS' if row['on']['found'] else 'MISS'} "
            f"{row['on']['ranks']} candidates={row['on']['candidates']}"
        )
    for mode, summary in report["summary"].items():
        print(f"  {mode:>3}: {summary}")
    if args.json:
        args.json.write_text(json.dumps(report, indent=2))
    off, on = report["summary"]["off"], report["summary"]["on"]
    if args.max_recall_drop is not None and on["recall"] < off["recall"] - args.max_recall_drop:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
