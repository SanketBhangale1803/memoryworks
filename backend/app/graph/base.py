from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any


@dataclass
class GraphEvidence:
    chunk_id: str
    text: str
    source_type: str
    source_title: str
    source_url: str
    service_names: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    score: float = 0.0
    graph_paths: list[str] = field(default_factory=list)


class GraphStore(ABC):
    @contextmanager
    def batch(self) -> Iterator[None]:
        """Group the writes made inside the block. Stores that commit each write
        cheaply (the in-memory one) need do nothing; see ArcadeDBGraphStore."""
        yield

    @abstractmethod
    def health(self) -> dict[str, Any]: ...

    @abstractmethod
    def initialize(self) -> None: ...

    @abstractmethod
    def upsert_project(self, project: dict[str, Any]) -> None: ...

    @abstractmethod
    def upsert_repository(self, repository: dict[str, Any]) -> None: ...

    @abstractmethod
    def upsert_service(self, service: dict[str, Any]) -> None: ...

    @abstractmethod
    def upsert_file(self, file: dict[str, Any]) -> None: ...

    @abstractmethod
    def upsert_issue(self, issue: dict[str, Any]) -> None: ...

    @abstractmethod
    def upsert_pull_request(self, pull_request: dict[str, Any]) -> None: ...

    @abstractmethod
    def upsert_slack_channel(self, channel: dict[str, Any]) -> None: ...

    @abstractmethod
    def upsert_slack_message(self, message: dict[str, Any]) -> None: ...

    @abstractmethod
    def upsert_evidence_source(self, source: dict[str, Any]) -> None: ...

    @abstractmethod
    def upsert_runbook_step(self, step: dict[str, Any]) -> None: ...

    @abstractmethod
    def upsert_agent_action(self, action: dict[str, Any]) -> None: ...

    @abstractmethod
    def upsert_operational_assertion(self, assertion: dict[str, Any]) -> None: ...

    @abstractmethod
    def upsert_change_impact(self, impact: dict[str, Any]) -> None: ...

    @abstractmethod
    def upsert_node(self, node_type: str, payload: dict[str, Any]) -> None: ...

    @abstractmethod
    def clear_repository_knowledge(self, project_id: str) -> None: ...

    @abstractmethod
    def delete_source_knowledge(
        self, project_id: str, source_id: str, source_type: str = ""
    ) -> int: ...

    @abstractmethod
    def delete_project_nodes(self, project_id: str, node_types: list[str]) -> int: ...

    @abstractmethod
    def delete_project(self, project_id: str) -> int: ...

    @abstractmethod
    def upsert_knowledge_item(self, item: dict[str, Any]) -> None: ...

    @abstractmethod
    def upsert_chunk(self, chunk: dict[str, Any]) -> None: ...

    @abstractmethod
    def upsert_runbook(self, runbook: dict[str, Any]) -> None: ...

    @abstractmethod
    def link(
        self, edge_type: str, from_type: str, from_id: str, to_type: str, to_id: str
    ) -> None: ...

    def link_chunk_to_service(self, chunk_id: str, service_id: str) -> None:
        self.link("CHUNK_REFERENCES_SERVICE", "KnowledgeChunk", chunk_id, "Service", service_id)

    def link_runbook_to_sources(self, runbook_id: str, source_ids: list[str]) -> None:
        for source_id in source_ids:
            self.link("RUNBOOK_USES_SOURCE", "Runbook", runbook_id, "KnowledgeItem", source_id)

    def link_file_to_chunk(self, file_id: str, chunk_id: str) -> None:
        self.link("FILE_HAS_CHUNK", "File", file_id, "KnowledgeChunk", chunk_id)
        self.link("CHUNK_DERIVED_FROM_FILE", "KnowledgeChunk", chunk_id, "File", file_id)

    def stale_chunks(
        self, project_id: str, embedding_model: str, embedding_version: int, limit: int = 100_000
    ) -> list[dict[str, Any]]:
        """Chunks that predate the content-hash/context-window index or the
        current embedding model, so the startup backfill must upgrade them."""
        return [
            chunk
            for chunk in self.list_nodes(project_id, "KnowledgeChunk", limit)
            if not (
                chunk.get("content_hash")
                and chunk.get("context_window")
                and chunk.get("embedding_model") == embedding_model
                and int(chunk.get("embedding_version") or 0) == embedding_version
            )
        ]

    # --- HCAG activation (docs/ARCHITECTURE.md, "HCAG activation") -------------
    # A question loads only the sources it activates. These defaults scan the
    # store and exist so every implementation (and the in-memory test store)
    # supports the walk; ArcadeDB overrides them with indexed queries.

    def activate_sources(
        self,
        project_id: str,
        query_embedding: list[float],
        terms: list[str],
        *,
        windows: list[str] | None = None,
        limit: int = 30,
    ) -> list[tuple[str, float]]:
        """Top KnowledgeItems for a question: centroid similarity plus term overlap,
        restricted to the active context windows when any are given."""
        wanted = set(windows or [])
        groups: dict[str, list[dict[str, Any]]] = {}
        for chunk in self.list_nodes(project_id, "KnowledgeChunk", 1_000_000):
            item_id = str(chunk.get("item_id") or "")
            if not item_id or (wanted and chunk.get("context_window") not in wanted):
                continue
            groups.setdefault(item_id, []).append(chunk)
        query_terms = {term.casefold() for term in terms}
        scored: list[tuple[str, float]] = []
        for item_id, chunks in groups.items():
            centroid = mean_vector([chunk.get("embedding") or [] for chunk in chunks])
            item_terms = {
                str(term).casefold()
                for chunk in chunks
                for term in decode_terms(chunk.get("search_terms"))
            }
            overlap = len(query_terms & item_terms) / max(1, len(query_terms))
            scored.append((item_id, cosine(query_embedding, centroid) + overlap))
        scored.sort(key=lambda pair: pair[1], reverse=True)
        return scored[:limit]

    def neighbour_items(
        self, project_id: str, item_ids: list[str], *, limit: int = 10
    ) -> list[str]:
        """KnowledgeItems one graph hop from these (same file's imports, the
        services they mention, PRs that touched them). Default: none."""
        return []

    def chunks_for_items(self, project_id: str, item_ids: list[str]) -> list[dict[str, Any]]:
        """Chunk records of the given sources only."""
        wanted = set(item_ids)
        return [
            chunk
            for chunk in self.list_nodes(project_id, "KnowledgeChunk", 1_000_000)
            if chunk.get("item_id") in wanted
        ]

    def nearest_chunks(
        self, project_id: str, query_embedding: list[float], *, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Project-wide top chunks by vector similarity (the recall lane)."""
        chunks = self.list_nodes(project_id, "KnowledgeChunk", 1_000_000)
        chunks.sort(key=lambda c: cosine(query_embedding, c.get("embedding") or []), reverse=True)
        return chunks[:limit]

    @abstractmethod
    def retrieve_context(
        self,
        project_id: str,
        query: str,
        service_name: str | None = None,
        limit: int = 12,
        *,
        rerank: bool = True,
    ) -> list[GraphEvidence]: ...

    @abstractmethod
    def traverse_context(
        self,
        project_id: str,
        query: str,
        *,
        max_hops: int = 3,
        limit: int = 12,
    ) -> list[GraphEvidence]:
        """Retrieve evidence reached through bounded, query-seeded graph traversal."""
        ...

    @abstractmethod
    def get_retrieval_trace(
        self, project_id: str, chunk_ids: list[str]
    ) -> list[dict[str, Any]]: ...

    @abstractmethod
    def node_counts(self, project_id: str | None = None) -> dict[str, int]: ...

    @abstractmethod
    def edge_counts(self, project_id: str | None = None) -> dict[str, int]: ...

    @abstractmethod
    def graph_summary(self, project_id: str) -> dict[str, Any]: ...

    @abstractmethod
    def list_nodes(
        self, project_id: str, node_type: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]: ...

    @abstractmethod
    def list_edges(
        self, project_id: str, edge_type: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]: ...

    @abstractmethod
    def service_graph(self, project_id: str, service_name: str) -> dict[str, Any]: ...

    @abstractmethod
    def file_graph(self, project_id: str, path: str) -> dict[str, Any]: ...

    @abstractmethod
    def reset(self) -> None: ...


def mean_vector(vectors: list[list[float]]) -> list[float]:
    vectors = [vector for vector in vectors if vector]
    if not vectors:
        return []
    width = len(vectors[0])
    vectors = [vector for vector in vectors if len(vector) == width]
    return [sum(values) / len(vectors) for values in zip(*vectors, strict=True)]


def cosine(left: list[float], right: list[float]) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    norm = (sum(a * a for a in left) ** 0.5) * (sum(b * b for b in right) ** 0.5)
    return dot / norm if norm else 0.0


def decode_terms(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(term) for term in value]
    if isinstance(value, str) and value.startswith("["):
        import json

        try:
            decoded = json.loads(value)
        except ValueError:
            return []
        return [str(term) for term in decoded] if isinstance(decoded, list) else []
    return []
