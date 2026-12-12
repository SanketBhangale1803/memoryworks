"""HCAG activation: load only the sources a question activates.

The walk is described in docs/ARCHITECTURE.md ("HCAG activation"):

1. windows: the routed window, when routing picked a specific one (a boost, never a filter)
2. activate_sources: the top sources in those windows (centroid + term overlap)
3. neighbour_items: one graph hop from those sources
4. activation_chunks_for_items: a bounded sample of each activated source's chunks
5. nearest_chunks: a project-wide vector lane, so a detail buried in a source
   whose centroid did not match is still a candidate
6. rank_records over the few hundred candidates

Every step is a bounded store query. Nothing here loads a whole project, so
memory per question does not grow with the project.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .base import GraphEvidence, GraphStore
from .dialogue import dialogue_links

logger = logging.getLogger(__name__)

# Replaying 57 logged production questions (2026-12-10): 30 sources agreed with
# the full load's top 10 on 95.5%, 60 on 98.2%; what 60 still misses is noise
# that long agent briefs pull in (archived plans, unrelated tests).
SOURCE_LIMIT = 60
NEIGHBOUR_LIMIT = 10
RECALL_LIMIT = 50
PROJECT_WINDOW = "company_memory.project_memory"
MAX_QUERY_TERMS = 16


def bounded_query(query: str) -> str:
    """Keep the opening intent and technical anchors within the lane's IDF budget."""
    from .graph_ranker import STOP, TOKEN_RE

    words: dict[str, str] = {}
    counts: Counter[str] = Counter()
    for word in TOKEN_RE.findall(query):
        key = word.lower()
        if key not in STOP:
            counts[key] += 1
            words.setdefault(key, word)
    if len(counts) <= MAX_QUERY_TERMS and len(query) <= 800:
        return query

    anchors = [
        key
        for key, word in words.items()
        if any(c in word.strip(".-") for c in "_.-") or any(c.isupper() for c in word[1:])
    ]
    frequent = [key for key, _ in counts.most_common(MAX_QUERY_TERMS)]
    priority = dict.fromkeys([*list(words)[:6], *anchors, *frequent])
    selected = set(list(priority)[:MAX_QUERY_TERMS])
    return " ".join(word for key, word in words.items() if key in selected)[:800]


@dataclass
class ActivationTrace:
    windows: list[str]
    sources: list[tuple[str, float]]
    neighbours: list[str]
    widened: bool
    recall_chunks: int
    candidates: int
    cache_hits: int
    milliseconds: int = 0
    candidate_ids: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "windows": self.windows,
            "sources": len(self.sources),
            "neighbours": len(self.neighbours),
            "widened": self.widened,
            "recall_chunks": self.recall_chunks,
            "candidates": self.candidates,
            "cache_hits": self.cache_hits,
            "ms": self.milliseconds,
        }


class HotSet:
    """Chunks of recently activated sources, bounded by bytes rather than projects.

    Keyed by project version as well as source, so an import into the project
    retires its entries instead of serving stale chunks.
    """

    def __init__(self, budget_bytes: int):
        self.budget = budget_bytes
        self.used = 0
        self._entries: OrderedDict[tuple[str, str, str], tuple[list[dict[str, Any]], int]] = (
            OrderedDict()
        )
        self._lock = threading.Lock()

    def load(
        self,
        project_id: str,
        version: str,
        item_ids: list[str],
        fetch: Callable[[list[str]], list[dict[str, Any]]],
    ) -> tuple[list[dict[str, Any]], int]:
        found: list[dict[str, Any]] = []
        missing: list[str] = []
        with self._lock:
            for item_id in item_ids:
                key = (project_id, version, item_id)
                entry = self._entries.get(key)
                if entry is None:
                    missing.append(item_id)
                    continue
                self._entries.move_to_end(key)
                found.extend(entry[0])
        hits = len(item_ids) - len(missing)
        if missing:
            fetched = fetch(missing)
            by_item: dict[str, list[dict[str, Any]]] = {item_id: [] for item_id in missing}
            for chunk in fetched:
                by_item.setdefault(str(chunk.get("item_id") or ""), []).append(chunk)
            with self._lock:
                for item_id, chunks in by_item.items():
                    size = sum(_chunk_bytes(chunk) for chunk in chunks)
                    if size > self.budget:
                        continue  # one source larger than the whole cache is served, not kept
                    self._entries[(project_id, version, item_id)] = (chunks, size)
                    self.used += size
                while self.used > self.budget and self._entries:
                    _, (_, size) = self._entries.popitem(last=False)
                    self.used -= size
            found.extend(fetched)
        return found, hits

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self.used = 0


def _chunk_bytes(chunk: dict[str, Any]) -> int:
    # Text plus the embedding as Python floats (~24 bytes each with list overhead).
    return len(str(chunk.get("text") or "")) + 24 * len(chunk.get("embedding") or []) + 512


_hot_set: HotSet | None = None


def hot_set() -> HotSet:
    global _hot_set
    if _hot_set is None:
        from app.core.config import settings

        _hot_set = HotSet(max(1, settings.hcag_active_cache_mb) * 1024 * 1024)
    return _hot_set


def activate(
    store: GraphStore,
    project_id: str,
    query: str,
    *,
    route_window: str = "",
    query_vector: list[float] | None = None,
    project_version: str = "",
) -> tuple[list[dict[str, Any]], ActivationTrace]:
    """Candidate chunk records for one question, loaded by activation only."""
    from app.retrieval.semantic import get_semantic_provider

    from .graph_ranker import _tokens

    started = time.perf_counter()
    provider = get_semantic_provider()
    vector = query_vector if query_vector is not None else provider.embed_query(query)
    # Hash embeddings (tests, degraded mode) are not semantic: weight them as the
    # ranker does (8 vs 24) so they cannot outvote rare matching terms.
    vector_weight = 1.0 if getattr(provider, "semantic", False) else 1 / 3
    terms = list(dict.fromkeys(_tokens(query)))
    # project_memory is where routing lands when nothing specific matched, and
    # most sources live there: boosting it would push policies, decisions and
    # incidents (their own windows) below ordinary files. Only a specific route
    # earns a boost.
    windows = [route_window] if route_window and route_window != PROJECT_WINDOW else []
    sources = store.activate_sources(
        project_id, vector, terms, windows=windows, limit=SOURCE_LIMIT, vector_weight=vector_weight
    )
    widened = False
    source_ids = [item_id for item_id, _ in sources]
    neighbours = [
        item_id
        for item_id in store.neighbour_items(project_id, source_ids, limit=NEIGHBOUR_LIMIT)
        if item_id not in source_ids
    ]
    chunks, hits = hot_set().load(
        project_id,
        project_version,
        source_ids + neighbours,
        lambda ids: store.activation_chunks_for_items(project_id, ids),
    )
    recall = store.nearest_chunks(project_id, vector, limit=RECALL_LIMIT)
    candidates: dict[str, dict[str, Any]] = {}
    for chunk in [*chunks, *recall]:
        chunk_id = str(chunk.get("id") or "")
        if chunk_id and chunk_id not in candidates:
            candidates[chunk_id] = chunk
    scores, names = dialogue_links(list(candidates.values()), query)
    if names and len(sources) == SOURCE_LIMIT and len(neighbours) < NEIGHBOUR_LIMIT:
        # One extra source lookup when the first window was saturated. Charge
        # these sessions to the existing neighbour budget and never recurse.
        linked = store.activate_sources(
            project_id, vector, names, windows=windows, limit=6, vector_weight=vector_weight
        )
        extra = [item for item, _ in linked if item not in source_ids and item not in neighbours][
            : NEIGHBOUR_LIMIT - len(neighbours)
        ]
        if extra:
            more, cached = hot_set().load(
                project_id,
                project_version,
                extra,
                lambda ids: store.activation_chunks_for_items(project_id, ids),
            )
            hits += cached
            neighbours.extend(extra)
            widened = True
            for chunk in more:
                candidates.setdefault(chunk["id"], chunk)
            scores, _ = dialogue_links(list(candidates.values()), query)
    for chunk_id, score in scores.items():
        candidates[chunk_id] = {**candidates[chunk_id], "dialogue_score": score}
    # Preserve the original question's dense ranking across lexical rewrites.
    # Copy annotations onto request-local records only.
    if getattr(provider, "semantic", False):
        for rank, hit in enumerate(recall[:5], 1):
            chunk_id = hit.get("id")
            if chunk_id in candidates and hit.get("embedding_model") == provider.model_name:
                candidates[chunk_id] = {**candidates[chunk_id], "activation_rank": rank}
    trace = ActivationTrace(
        windows=windows,
        sources=sources,
        neighbours=neighbours,
        widened=widened,
        recall_chunks=len(recall),
        candidates=len(candidates),
        cache_hits=hits,
        milliseconds=int((time.perf_counter() - started) * 1000),
        candidate_ids=list(candidates),
    )
    return list(candidates.values()), trace


def retrieve(
    store: GraphStore,
    project_id: str,
    query: str,
    service_name: str | None = None,
    limit: int = 12,
    *,
    rerank: bool = True,
    route_window: str = "",
    project_version: str = "",
    activated: tuple[list[dict[str, Any]], ActivationTrace] | None = None,
) -> tuple[list[GraphEvidence], ActivationTrace]:
    """Rank the activated candidates with the same ranker the full load uses.

    ``activated`` reuses one activation for every rewrite of a question: a
    rewrite only changes the ranking, and activating per rewrite (3-4 per
    question) timed out the answer's 15 s retrieval lane in production.
    """
    from .graph_ranker import rank_records

    records, trace = activated or activate(
        store,
        project_id,
        query,
        route_window=route_window,
        project_version=project_version,
    )
    from .graph_ranker import _tokens

    corpus = store.term_statistics(project_id, list(dict.fromkeys(_tokens(query))))
    ranked = (
        rank_records(records, query, service_name, limit, rerank=rerank, corpus=corpus)
        if records
        else []
    )
    for item in ranked:
        item.metadata["hcag_activation"] = trace.summary()
    return ranked, trace


def shadow_report(
    full: list[GraphEvidence], trace: ActivationTrace, *, top: int = 10
) -> dict[str, Any]:
    """How much of the full load's top results activation would have had as candidates."""
    wanted = [item.chunk_id for item in full[:top]]
    have = set(trace.candidate_ids)
    covered = sum(1 for chunk_id in wanted if chunk_id in have)
    return {
        "candidate_recall": round(covered / len(wanted), 3) if wanted else 1.0,
        "full_top": len(wanted),
        "missed": [chunk_id for chunk_id in wanted if chunk_id not in have],
        **trace.summary(),
    }
