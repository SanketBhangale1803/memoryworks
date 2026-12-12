from __future__ import annotations

import json
import logging
import math
import re
import sys
import threading
from collections import Counter
from collections.abc import Iterator
from collections.abc import Set as AbstractSet
from contextlib import contextmanager, suppress
from functools import cached_property
from time import monotonic, sleep
from typing import Any
from uuid import uuid4

from app.core import activity
from app.core.config import settings

from .arcade_client import ArcadeClient, ArcadeDBError, ArcadeDBUnavailable
from .base import WINDOW_BOOST, GraphEvidence, GraphStore, decode_terms
from .graph_ranker import _tokens, rank_prepared, rank_records
from .migrations import ACTIVATION_VECTOR_FIELDS, schema_commands, vector_index_command
from .project_index import (
    PreparedChunks,
    ProjectTooLargeToIndex,
    project_indexes,
    project_version,
)
from .schema import EDGE_TYPES, PROJECT_SCOPED_VERTEX_TYPES, VERTEX_TYPES
from .traversal import (
    CONTEXT_RELATIONSHIPS,
    SEED_FIELDS,
    evidence_from_hits,
    find_traversal_hits,
    searchable_text,
)

__all__ = ["ArcadeDBGraphStore", "ProjectTooLargeToIndex", "rank_records"]

logger = logging.getLogger(__name__)


# A parameter reference in a statement, renamed per statement when several are
# sent as one script so their parameters cannot collide.
_PARAM = re.compile(r"(?<![:\w]):([A-Za-z_]\w*)")

# Fields read by traversal seed matching (find_traversal_hits).
_TRAVERSAL_SEED_FIELDS = ",".join(SEED_FIELDS)
# KnowledgeItem and ContextEnvelope are never seed candidates in traversal;
# traversal only needs their id for path reachability.
_TRAVERSAL_ID_ONLY_TYPES = frozenset({"KnowledgeItem", "ContextEnvelope"})
# Non-project-scoped vertex types reached from project-scoped owners.
_SCOPED_SHARED_TYPES = (
    ("Language", "File", "FILE_WRITTEN_IN_LANGUAGE"),
    ("Dependency", "Package", "PACKAGE_HAS_DEPENDENCY"),
)
# Project-scoped vertex types ordered with Project keyed on id.
_PROJECT_EDGE_SOURCES: tuple[tuple[str, str], ...] = (("Project", "id"),) + tuple(
    (vertex_type, "project_id")
    for vertex_type in PROJECT_SCOPED_VERTEX_TYPES
    if vertex_type != "Project"
)

_CHUNK_ACTIVATION_ARRAYS = ("embedding", "unindexed_embedding", "activation_terms")
_EMBEDDING_PROJECTION = "ifnull(embedding, unindexed_embedding) AS embedding"


def _activation_on() -> bool:
    return (settings.hcag_activation or "off").casefold() == "on"


def _queue_chunk_delete(project_id: str, item_id: str, source_id: str, chunks: int) -> None:
    from app.core.database import connect, utcnow

    with connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO graph_pending_deletes"
            "(project_id,item_id,source_id,chunk_count,created_at) VALUES (?,?,?,?,?)",
            (project_id, item_id, source_id, chunks, utcnow()),
        )


def _removed_items(project_id: str) -> set[str]:
    """Items whose chunks still exist but whose source was deleted."""
    from app.core.database import rows

    return {
        row["item_id"]
        for row in rows(
            "SELECT item_id FROM graph_pending_deletes WHERE project_id=?", (project_id,)
        )
    }


def _in_project(project_id: str, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop records whose own project_id differs from the one queried.

    ArcadeDB 26.5.1 trusts its indexes: on 2026-12-11 a stale
    KnowledgeChunk[project_id] index, left behind by deletes whose record
    slots were reused, returned 284 chunks of another project for a
    project-scoped query. The value on the record is the authority.
    """
    return [record for record in records if record.get("project_id", project_id) == project_id]


def _without_removed(project_id: str, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    records = _in_project(project_id, records)
    removed = _removed_items(project_id)
    if not removed:
        return records
    return [record for record in records if record.get("item_id") not in removed]


# ArcadeDB names a "BY ITEM" index without the spaces.
ACTIVATION_LOOKUP_INDEXES = (
    "KnowledgeChunk[project_id,embedding_dimensions,embedding_has_norm]",
    "KnowledgeChunk[project_id,activation_termsbyitem]",
    "KnowledgeItem[project_id,centroid_dimensions,centroid_has_norm]",
    "KnowledgeItem[project_id,search_termsbyitem]",
    "KnowledgeItem[project_id,context_windowsbyitem]",
)
_RID_RE = re.compile(r"#\d+:\d+")
# ArcadeDB 26.5.1 errors from a stale activation lookup index. On 2026-12-10
# every chunk delete in production failed with NegativeArraySizeException until
# the boolean-key embedding index was rebuilt.
# Projects whose chunks or items were deleted since the last index drift check.
_DRIFT_SUSPECTS: set[str] = set()
_STALE_INDEX_ERRORS = ("NegativeArraySizeException", "BufferUnderflowException")
_DIMENSION_MISMATCH = re.compile(r"does not match index dimension (\d+)")
_ACTIVATION_CHUNKS_PER_ITEM = 8
_VECTOR_SCOPE_LIMIT = 4_096
_VECTOR_OVERFETCH = 4
_GRAPH_LIST_LIMIT = 1_000
_TRACE_EDGE_LIMIT = 120


def _read_embedding(value: Any) -> list[float]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return value if isinstance(value, list) else []


def _chunk_activation_fields(chunk: dict[str, Any], dimensions: int | None) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    if "embedding" in chunk:
        embedding = _read_embedding(chunk["embedding"])
        indexable = len(embedding) == dimensions
        # The index rejects other widths. Keep exactly one copy of the vector,
        # in the unindexed field when full ranking is the only consumer.
        fields.update(
            embedding=embedding if indexable else None,
            unindexed_embedding=embedding if embedding and not indexable else None,
            embedding_dimensions=len(embedding) if dimensions is not None else None,
            embedding_has_norm=indexable and any(embedding),
        )
    if "search_terms" in chunk:
        fields["activation_terms"] = sorted(
            {term.casefold() for term in decode_terms(chunk["search_terms"])}
        )
    return fields


def _thread_key(item: dict[str, Any]) -> str | None:
    if item.get("source_type") not in {"slack", "slack_export"}:
        return None
    metadata = item.get("metadata_json") or {}
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return None
    if not isinstance(metadata, dict):
        return None
    channel = metadata.get("channel_id")
    root = metadata.get("thread_ts") or metadata.get("timestamp")
    project = item.get("project_id")
    return f"{project}:{channel}:{root}" if project and channel and root else None


class _WriteBatch:
    def __init__(self) -> None:
        self.statements: list[tuple[str, dict[str, Any]]] = []
        self.edge_keys: set[str] = set()
        self.activation_items: set[tuple[str, str]] = set()
        self.committed_items: set[tuple[str, str]] = set()
        self.revision = uuid4().hex


class ArcadeDBGraphStore(GraphStore):
    # Statements per transaction when writes are batched: large enough that a
    # document's chunks and edges commit in a few round trips, small enough that
    # one request stays a few megabytes even with embeddings in every chunk.
    BATCH_SIZE = 200
    ACTIVATION_BACKFILL_BATCH = 25
    # A source with more chunks than this is deleted by the worker, not the request.
    INLINE_DELETE_CHUNKS = 100
    CHUNK_DELETE_BATCH = 100
    ACTIVATION_BACKFILL_PAUSE = 0.25

    def __init__(self, client: ArcadeClient | None = None):
        self.client = client or ArcadeClient()
        self._local = threading.local()
        self._activation_dimensions: int | None = None
        # project id -> (project version, chunk count) for projects over the cap
        self._too_large: dict[str, tuple[tuple[Any, ...], int]] = {}

    @contextmanager
    def batch(self) -> Iterator[None]:
        """Send the writes made inside the block as a few transactions, not one each.

        Every upsert and edge used to be its own HTTP request and its own commit;
        a 300-chunk document made over a thousand. Inside a batch they are
        buffered and committed ``BATCH_SIZE`` at a time as one SQL script. Reads
        are not buffered, so code inside a batch must not read what it just
        wrote. Whatever was buffered is still sent if the block raises, as each
        write would have been before.
        """
        if getattr(self._local, "batch", None) is not None:
            yield  # nested: the outer batch sends everything
            return
        self._local.batch = _WriteBatch()
        failed = False
        try:
            yield
        except BaseException:
            failed = True
            raise
        finally:
            pending, self._local.batch = self._local.batch, None
            if failed:
                with suppress(Exception):
                    self._finish_batch(pending)
            else:
                self._finish_batch(pending)

    def _finish_batch(self, pending: _WriteBatch) -> None:
        self._flush(pending)
        if pending.committed_items:
            with self.batch():
                for project_id, item_id in sorted(pending.committed_items):
                    self._refresh_activation_item(project_id, item_id, pending.revision)

    def _write(self, command: str, params: dict[str, Any], language: str = "sql") -> None:
        pending = getattr(self._local, "batch", None)
        if pending is None:
            self.client.command(command, params, language=language)
            return
        pending.statements.append((command, params))
        if len(pending.statements) >= self.BATCH_SIZE:
            self._flush(pending)

    def _flush(self, pending: _WriteBatch) -> None:
        if not pending.statements:
            return
        lines = ["BEGIN;"]
        merged: dict[str, Any] = {}
        pending.statements.extend(
            (
                "UPDATE KnowledgeItem SET activation_revision=:revision WHERE id=:item_id "
                "AND project_id=:project_id",
                {"project_id": project_id, "item_id": item_id, "revision": pending.revision},
            )
            for project_id, item_id in sorted(pending.activation_items)
        )
        for index, (command, params) in enumerate(pending.statements):
            prefix = f"s{index}_"
            lines.append(_PARAM.sub(lambda m, p=prefix: f":{p}{m.group(1)}", command).strip())
            if not lines[-1].endswith(";"):
                lines[-1] += ";"
            merged.update({f"{prefix}{key}": value for key, value in params.items()})
        lines.append("COMMIT RETRY 5;")
        pending.statements = []
        self.client.command("\n".join(lines), merged, language="sqlscript")
        pending.committed_items.update(pending.activation_items)
        pending.activation_items.clear()

    def health(self) -> dict[str, Any]:
        status = self.client.health()
        if status.get("connected"):
            try:
                status["node_counts"] = self.node_counts()
                status["edge_counts"] = self.edge_counts()
            except Exception as exc:
                status["count_error"] = str(exc)
        return status

    def initialize(self) -> None:
        self.client.ensure_database()
        for command in schema_commands():
            try:
                self.client.command(command)
            except Exception as exc:
                message = str(exc).lower()
                if "already exists" not in message and "already defined" not in message:
                    raise
        self._initialize_activation_indexes()

    @cached_property
    def _provider_dimensions(self) -> int:
        from app.retrieval.semantic import get_semantic_provider

        dimensions = len(get_semantic_provider().embed_query("MemoryWorks activation index"))
        if not dimensions:
            raise ValueError("The active embedding provider returned an empty vector")
        return dimensions

    def _index_width_matches(self, name: str, dimensions: int) -> bool:
        # schema:indexes in ArcadeDB 26.5.1 omits dimensions. The cosine index
        # checks width before rejecting a zero query, so this probes metadata
        # without searching or triggering a graph build.
        try:
            self.client.query(
                "SELECT vectorNeighbors(:index_name, :probe_vector, 1) AS neighbours",
                {"index_name": name, "probe_vector": [0.0] * dimensions},
            )
        except ArcadeDBError as exc:
            if "zero vector" in str(exc):
                return True
            mismatch = _DIMENSION_MISMATCH.search(str(exc))
            if not mismatch:
                raise
            logger.warning(
                "ArcadeDB HCAG activation unavailable. %s has width %s and the active provider has width %d.",
                name,
                mismatch.group(1),
                dimensions,
            )
            return False
        return True

    def _initialize_activation_indexes(self) -> None:
        self._activation_dimensions = None
        dimensions = self._provider_dimensions
        names = {f"{node_type}[{field}]" for node_type, field in ACTIVATION_VECTOR_FIELDS}
        existing = {
            row["name"]
            for row in self.client.query(
                "SELECT name FROM schema:indexes WHERE name IN :names", {"names": sorted(names)}
            )
        }
        if not all(self._index_width_matches(name, dimensions) for name in sorted(existing)):
            return
        for node_type, field in ACTIVATION_VECTOR_FIELDS:
            name = f"{node_type}[{field}]"
            if name in existing:
                continue
            if node_type == "KnowledgeChunk" and self.client.query(
                "SELECT id FROM KnowledgeChunk WHERE embedding_dimensions IS NULL "
                "AND embedding IS NOT NULL LIMIT 1"
            ):
                # The worker moves incompatible legacy vectors out of the
                # indexed property before building the chunk index.
                continue
            self.client.command(vector_index_command(node_type, field, dimensions))
            if not self._index_width_matches(name, dimensions):
                return
        self._activation_dimensions = dimensions

    def _require_activation_dimensions(self) -> int:
        if self._activation_dimensions is None:
            raise RuntimeError("ArcadeDB HCAG activation is unavailable. Check the startup logs.")
        return self._activation_dimensions

    def _upsert(
        self, vertex_type: str, payload: dict[str, Any], *, arrays: tuple[str, ...] = ()
    ) -> None:
        safe = {
            key: (
                json.dumps(value) if isinstance(value, dict | list) and key not in arrays else value
            )
            for key, value in payload.items()
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
        }
        if "id" not in safe:
            raise ValueError(f"{vertex_type} payload missing id")
        assignments = ", ".join(f"{key}=:{key}" for key in safe if key != "id")
        if assignments:
            self._write(f"UPDATE {vertex_type} SET {assignments} UPSERT WHERE id=:id", safe)
        else:
            self._write(f"UPDATE {vertex_type} SET id=:id UPSERT WHERE id=:id", safe)

    def upsert_node(self, node_type: str, payload: dict[str, Any]) -> None:
        if node_type not in VERTEX_TYPES:
            raise ValueError(f"Unsupported graph node type: {node_type}")
        if node_type == "KnowledgeChunk":
            self.upsert_chunk(payload)
        elif node_type == "KnowledgeItem":
            self.upsert_knowledge_item(payload)
        else:
            self._upsert(node_type, payload)

    def upsert_project(self, project: dict[str, Any]) -> None:
        self._upsert("Project", project)

    def upsert_repository(self, repository: dict[str, Any]) -> None:
        self._upsert("Repository", repository)

    def upsert_service(self, service: dict[str, Any]) -> None:
        self._upsert("Service", service)

    def upsert_file(self, file: dict[str, Any]) -> None:
        self._upsert("File", file)

    def upsert_issue(self, issue: dict[str, Any]) -> None:
        self._upsert("Issue", issue)

    def upsert_pull_request(self, pull_request: dict[str, Any]) -> None:
        self._upsert("PullRequest", pull_request)

    def upsert_slack_channel(self, channel: dict[str, Any]) -> None:
        self._upsert("SlackChannel", channel)

    def upsert_slack_message(self, message: dict[str, Any]) -> None:
        self._upsert("SlackMessage", message)

    def upsert_evidence_source(self, source: dict[str, Any]) -> None:
        self._upsert("EvidenceSource", source)

    def upsert_runbook_step(self, step: dict[str, Any]) -> None:
        self._upsert("RunbookStep", step)

    def upsert_agent_action(self, action: dict[str, Any]) -> None:
        self._upsert("AgentAction", action)

    def upsert_operational_assertion(self, assertion: dict[str, Any]) -> None:
        self._upsert("OperationalAssertion", assertion)

    def upsert_change_impact(self, impact: dict[str, Any]) -> None:
        self._upsert("ChangeImpact", impact)

    def clear_repository_knowledge(self, project_id: str) -> None:
        for source_type in (
            "repo_file",
            "github_issue",
            "pull_request",
            "repository_metadata",
            "github_commit",
        ):
            self.client.command(
                "DELETE FROM KnowledgeChunk WHERE project_id=:project_id AND source_type=:source_type",
                {"project_id": project_id, "source_type": source_type},
            )
            self._delete_knowledge_items(project_id, source_type=source_type)
        for vertex_type in ("File", "Issue", "PullRequest", "Commit"):
            self.client.command(
                f"DELETE FROM {vertex_type} WHERE project_id=:project_id",
                {"project_id": project_id},
            )
        self.client.command(
            "DELETE FROM EvidenceSource WHERE project_id=:project_id "
            "AND source_type='repository_metadata'",
            {"project_id": project_id},
        )
        for vertex_type in (
            "Directory",
            "Package",
            "Service",
            "EnvironmentVariable",
            "ConfigKey",
            "DockerService",
            "Workflow",
            "Job",
            "Step",
            "Script",
            "Command",
            "Endpoint",
            "Function",
            "Class",
            "Module",
            "Import",
            "Label",
            "User",
            "Comment",
            "LogLine",
            "ErrorPattern",
            "ContextWindow",
        ):
            self.client.command(
                f"DELETE FROM {vertex_type} WHERE project_id=:project_id",
                {"project_id": project_id},
            )

    def delete_source_knowledge(
        self, project_id: str, source_id: str, source_type: str = ""
    ) -> int:
        """Remove a source from search now; free a large source's chunks in the background."""
        if source_id is None:
            raise ValueError("Source deletion requires a source ID")
        deleted = self._delete_knowledge_items(project_id, source_id=source_id)
        vertex_type = {
            "repo_file": "File",
            "github_issue": "Issue",
            "pull_request": "PullRequest",
        }.get(source_type, "EvidenceSource")
        self.client.command(
            f"DELETE FROM {vertex_type} WHERE project_id=:project_id AND id=:source_id",
            {"project_id": project_id, "source_id": source_id},
        )
        return deleted

    def _delete_knowledge_items(
        self, project_id: str, *, source_id: str | None = None, source_type: str | None = None
    ) -> int:
        """Check each record before deleting it or scheduling any of its chunks."""
        filters = {"project_id": project_id}
        if source_id is not None:
            filters["source_id"] = source_id
        if source_type is not None:
            filters["source_type"] = source_type
        where = " AND ".join(f"{field}=:{field}" for field in filters)
        after = ""
        deleted = 0
        while True:
            rows = self.client.query(
                "SELECT @rid AS rid, id, project_id, source_id, source_type FROM KnowledgeItem "
                f"WHERE {after}{where} ORDER BY @rid LIMIT :limit",
                {**filters, "limit": self.BATCH_SIZE},
            )
            owned = {}
            for row in rows:
                rid = str(row.get("rid", ""))
                if not _RID_RE.fullmatch(rid):
                    raise ArcadeDBError("unexpected record id in item delete batch")
                if all(row.get(field) == value for field, value in filters.items()):
                    owned[rid] = row["id"]
            if len(owned) < len(rows):
                _DRIFT_SUSPECTS.add(project_id)
                logger.error(
                    "Skipped %d mismatched or duplicate items for %s",
                    len(rows) - len(owned),
                    project_id,
                )
            if source_id is not None:
                for item_id in owned.values():
                    self._remove_item_chunks(project_id, item_id, source_id)
            if owned:
                self._delete_repairing_indexes(f"DELETE FROM [{','.join(owned)}]")
                _DRIFT_SUSPECTS.add(project_id)
                deleted += len(owned)
            if len(rows) < self.BATCH_SIZE:
                return deleted
            after = f"@rid>{rows[-1]['rid']} AND "

    def _remove_item_chunks(self, project_id: str, item_id: str, source_id: str) -> None:
        counted = self.client.query(
            "SELECT count(*) AS n FROM KnowledgeChunk "
            "WHERE project_id=:project_id AND item_id=:item_id",
            {"project_id": project_id, "item_id": item_id},
        )
        chunks = int((counted[0] if counted else {}).get("n") or 0)
        if chunks > self.INLINE_DELETE_CHUNKS:
            _queue_chunk_delete(project_id, item_id, source_id, chunks)
            return
        rids = self._owned_chunk_rids(project_id, item_id, self.INLINE_DELETE_CHUNKS)
        if rids:
            self._delete_repairing_indexes(f"DELETE FROM [{','.join(rids)}]")
            _DRIFT_SUSPECTS.add(project_id)

    def delete_project_nodes(self, project_id: str, node_types: list[str]) -> int:
        deleted = 0
        for node_type in node_types:
            if node_type not in VERTEX_TYPES or node_type == "Project":
                continue
            if node_type == "KnowledgeItem":
                deleted += self._delete_knowledge_items(project_id)
                continue
            records = self.client.query(
                f"SELECT count(*) AS count FROM {node_type} WHERE project_id=:project_id",
                {"project_id": project_id},
            )
            deleted += int((records[0] if records else {}).get("count", 0) or 0)
            self.client.command(
                f"DELETE FROM {node_type} WHERE project_id=:project_id",
                {"project_id": project_id},
            )
        return deleted

    def delete_project(self, project_id: str) -> int:
        deleted = self.delete_project_nodes(
            project_id, [node_type for node_type in VERTEX_TYPES if node_type != "Project"]
        )
        records = self.client.query(
            "SELECT count(*) AS count FROM Project WHERE id=:project_id",
            {"project_id": project_id},
        )
        deleted += int((records[0] if records else {}).get("count", 0) or 0)
        self.client.command(
            "DELETE FROM Project WHERE id=:project_id",
            {"project_id": project_id},
        )
        return deleted

    def upsert_knowledge_item(self, item: dict[str, Any]) -> None:
        if "source_type" in item and "metadata_json" in item:
            item = {**item, "thread_key": _thread_key(item)}
        self._upsert("KnowledgeItem", item)

    def upsert_chunk(self, chunk: dict[str, Any]) -> None:
        fields = _chunk_activation_fields(chunk, self._activation_dimensions)
        project_id = chunk.get("project_id")
        item_id = chunk.get("item_id")
        if project_id and item_id is None and (fields or "context_window" in chunk):
            # Stale-chunk upgrades and sanitization send partial upserts.
            current = self.client.query(
                "SELECT item_id FROM KnowledgeChunk WHERE id=:id AND project_id=:project_id",
                {"id": chunk["id"], "project_id": project_id},
            )
            item_id = current[0].get("item_id") if current else None
        if project_id and item_id:
            with self.batch():
                self._local.batch.activation_items.add((project_id, item_id))
                self._upsert("KnowledgeChunk", {**chunk, **fields}, arrays=_CHUNK_ACTIVATION_ARRAYS)
        else:
            self._upsert("KnowledgeChunk", {**chunk, **fields}, arrays=_CHUNK_ACTIVATION_ARRAYS)

    def upsert_runbook(self, runbook: dict[str, Any]) -> None:
        self._upsert("Runbook", runbook)

    def link(self, edge_type: str, from_type: str, from_id: str, to_type: str, to_id: str) -> None:
        if edge_type not in EDGE_TYPES:
            raise ValueError(f"Unsupported graph edge type: {edge_type}")
        # Both type names are spliced into the SQL text, so they must be known types.
        if from_type not in VERTEX_TYPES or to_type not in VERTEX_TYPES:
            raise ValueError(f"Unsupported graph node type: {from_type} -> {to_type}")
        edge_key = f"{edge_type}:{from_id}:{to_id}"
        pending = getattr(self._local, "batch", None)
        if pending is not None:
            # A document links each chunk to the same window and services;
            # within one batch, each edge is written once.
            if edge_key in pending.edge_keys:
                return
            pending.edge_keys.add(edge_key)
        script = (
            f"DELETE FROM {edge_type} WHERE edge_key=:edge_key; "
            f"CREATE EDGE {edge_type} FROM (SELECT FROM {from_type} WHERE id=:from_id) "
            f"TO (SELECT FROM {to_type} WHERE id=:to_id) SET edge_key=:edge_key;"
        )
        self._write(
            script,
            {"edge_key": edge_key, "from_id": from_id, "to_id": to_id},
            language="sqlscript",
        )

    # Chunk pages: small enough to bound one response, and paging gets past
    # ArcadeDB's 20,000-row cap on a single query.
    CHUNK_PAGE = 2000
    CHUNK_FIELDS = (
        "id,text,source_type,source_title,source_url,service_names,metadata_json,"
        f"search_terms,{_EMBEDDING_PROJECTION},"
        "embedding_model,embedding_version,content_hash,context_window,domain,subdomain,item_id,"
        "project_id"
    )

    def _load_chunks(self, project_id: str) -> list[dict[str, Any]]:
        if _activation_on():
            raise RuntimeError("Full chunk loads are disabled with HCAG activation")
        limit = settings.graph_index_max_project_chunks
        version = project_version(project_id)
        known = self._too_large.get(project_id)
        if known and known[0] == version and known[1] > limit:
            # Counting took ~2s on the 48k-chunk repository; once per change is enough.
            raise ProjectTooLargeToIndex(project_id, known[1], limit)
        counted = self.client.query(
            "SELECT count(*) AS n FROM KnowledgeChunk WHERE project_id=:project_id",
            {"project_id": project_id},
        )
        total = int((counted[0] if counted else {}).get("n") or 0)
        if total > limit:
            # Checked before any page is read: loading it is what runs out of memory.
            self._too_large[project_id] = (version, total)
            raise ProjectTooLargeToIndex(project_id, total, limit)
        records: list[dict[str, Any]] = []
        while True:
            page = self.client.query(
                f"SELECT {self.CHUNK_FIELDS} FROM KnowledgeChunk WHERE project_id=:project_id "
                "ORDER BY @rid SKIP :skip LIMIT :limit",
                {"project_id": project_id, "skip": len(records), "limit": self.CHUNK_PAGE},
            )
            records.extend(page)
            if len(page) < self.CHUNK_PAGE:
                return _without_removed(project_id, records)

    def _prepared(self, project_id: str) -> PreparedChunks:
        """The project's chunks, loaded once per change and shared (app.graph.project_index)."""
        if _activation_on():
            raise RuntimeError("Full project indexes are disabled with HCAG activation")
        return project_indexes.get(project_id, lambda: self._load_chunks(project_id), _tokens)

    def retrieve_context(
        self,
        project_id: str,
        query: str,
        service_name: str | None = None,
        limit: int = 12,
        *,
        rerank: bool = True,
    ) -> list[GraphEvidence]:
        if _activation_on():
            # HCAG_ACTIVATION=on: load only what the question activates, for every
            # caller, so no path builds the whole project's index.
            from . import activation

            ranked, _ = activation.retrieve(
                self,
                project_id,
                query,
                service_name,
                limit=limit,
                rerank=rerank,
                project_version=str(project_version(project_id)),
            )
            return ranked
        return rank_prepared(self._prepared(project_id), query, service_name, limit, rerank=rerank)

    def _activation_count(self, node_type: str, where: str, params: dict[str, Any]) -> int:
        rows = self.client.query(
            f"SELECT count(*) AS n FROM {node_type} WHERE project_id=:project_id{where}", params
        )
        return int(rows[0].get("n") or 0) if rows else 0

    def _vector_neighbours(
        self, node_type: str, field: str, dimensions: str, projection: str, params: dict[str, Any]
    ) -> list[dict[str, Any]]:
        scope = f"project_id=:project_id AND {dimensions}=:dimensions AND {field}_has_norm=true"
        index = f"'{node_type}[{field}]'"
        prefix = f"SELECT {projection} FROM (SELECT expand(vectorNeighbors({index}, :query_vector, "
        suffix = f"))) WHERE {scope} ORDER BY distance LIMIT :limit"
        if not _activation_on():
            return self.client.query(
                prefix
                + f":limit, {{filter: (SELECT @rid FROM {node_type} WHERE {scope}).@rid}}"
                + suffix,
                params,
            )

        # The index takes a list of RIDs, so cap its project allowlist too. A
        # bounded global probe can recover chunks outside that list. Both lanes
        # enforce project scope in SQL before returning records to the client.
        scoped = (
            prefix
            + f":limit, {{filter: (SELECT @rid FROM {node_type} WHERE {scope} LIMIT :scope_limit).@rid}}"
            + suffix
        )
        broad = prefix + ":overfetch" + suffix
        limit = params["limit"]
        rows = self.client.query(
            f"SELECT expand(unionAll(({scoped}), ({broad}))) LIMIT :merged_limit",
            {
                **params,
                "scope_limit": _VECTOR_SCOPE_LIMIT,
                "overfetch": limit * _VECTOR_OVERFETCH,
                "merged_limit": limit * 2,
            },
        )
        by_id: dict[str, dict[str, Any]] = {}
        for row in sorted(rows, key=lambda row: row["distance"]):
            by_id.setdefault(row["id"], row)
        return list(by_id.values())[:limit]

    def activate_sources(
        self,
        project_id: str,
        query_embedding: list[float],
        terms: list[str],
        *,
        windows: list[str] | None = None,
        limit: int = 30,
        vector_weight: float = 1.0,
    ) -> list[tuple[str, float]]:
        if limit <= 0:
            return []
        dimensions = self._require_activation_dimensions()
        params: dict[str, Any] = {"project_id": project_id, "limit": limit}
        ready = " AND activation_chunk_count>0"
        terms = list(dict.fromkeys(term.casefold() for term in terms))
        contributions = ["0.0"]
        matches = []
        if terms:
            total = max(1, self._activation_count("KnowledgeItem", ready, params))
            weights = []
            for term in terms:
                count = self._activation_count(
                    "KnowledgeItem",
                    ready + " AND search_terms CONTAINS :term",
                    {**params, "term": term},
                )
                weights.append(math.log(1 + total / (1 + count)))
            possible = sum(weights)
            for index, (term, weight) in enumerate(zip(terms, weights, strict=True)):
                params[f"term{index}"] = term
                params[f"weight{index}"] = weight / possible
                contributions.append(
                    f"(CASE WHEN search_terms CONTAINS :term{index} THEN :weight{index} ELSE 0.0 END)"
                )
            params["terms"] = terms
            matches.append("search_terms CONTAINSANY :terms")
        if windows:
            params.update(windows=windows, window_boost=WINDOW_BOOST)
            matches.append("context_windows CONTAINSANY :windows")
            contributions.append(
                "(CASE WHEN context_windows CONTAINSANY :windows THEN :window_boost ELSE 0.0 END)"
            )
        candidates = ""
        if vector_weight and len(query_embedding) == dimensions and any(query_embedding):
            vector = query_embedding
            params.update(
                dimensions=len(query_embedding), query_vector=vector, vector_weight=vector_weight
            )
            neighbours = self._vector_neighbours(
                "KnowledgeItem",
                "centroid",
                "centroid_dimensions",
                "id,distance",
                {
                    **params,
                    "query_vector": vector if vector_weight > 0 else [-value for value in vector],
                },
            )
            params["vector_ids"] = [row["id"] for row in neighbours]
            contributions.append(
                "(CASE WHEN centroid_dimensions=:dimensions AND centroid_has_norm=true THEN :vector_weight * "
                "vectorCosineSimilarity(:query_vector, centroid) ELSE 0.0 END)"
            )
            # Score every term/window match, even if it missed the vector top-K.
            # Sources without a comparable vector have cosine zero and may
            # also outrank negative vector matches.
            matches.extend(
                (
                    "id IN :vector_ids",
                    "centroid_dimensions IS NULL",
                    "centroid_dimensions<>:dimensions",
                    "centroid_has_norm=false",
                )
            )
            candidates = " AND (" + " OR ".join(matches) + ")"
        score = " + ".join(contributions)
        rows = self.client.query(
            f"SELECT id, project_id, ({score}).asDouble() AS score FROM KnowledgeItem "
            f"WHERE project_id=:project_id{ready}{candidates} ORDER BY score DESC LIMIT :limit",
            params,
        )
        return [(str(row["id"]), float(row["score"])) for row in _in_project(project_id, rows)]

    def neighbour_items(
        self, project_id: str, item_ids: list[str], *, limit: int = 10
    ) -> list[str]:
        if not item_ids or limit <= 0:
            return []
        params = {"project_id": project_id, "item_ids": item_ids}
        start = "MATCH {type:KnowledgeItem,where:(id IN :item_ids AND project_id=:project_id)}"
        scoped = "{where:(project_id=:project_id)}"
        end = (
            "{as:item,where:(project_id=:project_id AND id NOT IN :excluded)} "
            "RETURN DISTINCT item.id AS id, item.project_id AS project_id LIMIT :limit"
        )
        shared = (
            "'FILE_IMPORTS_MODULE','FILE_MENTIONS_SERVICE','SERVICE_DEFINED_IN_FILE',"
            "'ISSUE_MENTIONS_SERVICE','SLACK_MESSAGE_MENTIONS_SERVICE'"
        )
        edge_queries = (
            f"{start}.out('KNOWLEDGE_ITEM_DERIVED_FROM'){scoped}"
            ".both('FILE_IMPORTS_FILE','PR_TOUCHES_FILE','PR_REFERENCES_ISSUE',"
            f"'ISSUE_REFERENCES_FILE','SLACK_MESSAGE_REFERENCES_FILE'){scoped}"
            f".in('KNOWLEDGE_ITEM_DERIVED_FROM'){end}",
            f"{start}.out('KNOWLEDGE_ITEM_DERIVED_FROM'){scoped}"
            f".both({shared}){scoped}.both({shared}){scoped}.in('KNOWLEDGE_ITEM_DERIVED_FROM'){end}",
            f"{start}.in('CHUNK_DERIVED_FROM'){scoped}.out('CHUNK_REFERENCES_SERVICE'){scoped}"
            f".in('CHUNK_REFERENCES_SERVICE'){scoped}.out('CHUNK_DERIVED_FROM'){end}",
            f"{start}.in('CHUNK_DERIVED_FROM'){scoped}.out('CHUNK_REFERENCES_SERVICE'){scoped}"
            f".both('SERVICE_DEPENDS_ON_SERVICE','SERVICE_AFFECTS_SERVICE'){scoped}"
            f".in('CHUNK_REFERENCES_SERVICE'){scoped}.out('CHUNK_DERIVED_FROM'){end}",
        )
        # Slack stores a reply's parent timestamp in the item's metadata. The
        # indexed thread key connects replies and their root within a channel.
        thread_query = (
            "SELECT id, project_id FROM KnowledgeItem WHERE project_id=:project_id "
            "AND id NOT IN :excluded "
            "AND thread_key IN (SELECT thread_key FROM KnowledgeItem WHERE id IN :item_ids "
            "AND project_id=:project_id AND thread_key IS NOT NULL) LIMIT :limit"
        )
        found: list[str] = []
        for query in (edge_queries[0], thread_query, *edge_queries[1:]):
            rows = self.client.query(
                query, {**params, "excluded": item_ids + found, "limit": limit - len(found)}
            )
            found.extend(str(row["id"]) for row in _in_project(project_id, rows))
            if len(found) >= limit:
                break
        return found

    @staticmethod
    def _activation_chunks(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            (
                {**record, "embedding": _read_embedding(record["embedding"])}
                if isinstance(record.get("embedding"), str)
                else record
            )
            for record in records
        ]

    def chunks_for_items(self, project_id: str, item_ids: list[str]) -> list[dict[str, Any]]:
        if _activation_on():
            return self.activation_chunks_for_items(project_id, item_ids)
        removed = _removed_items(project_id)
        item_ids = [item_id for item_id in item_ids if item_id not in removed]
        if not item_ids:
            return []
        records: list[dict[str, Any]] = []
        while True:
            page = self.client.query(
                f"SELECT {self.CHUNK_FIELDS} FROM KnowledgeChunk WHERE item_id IN :item_ids "
                "AND project_id=:project_id ORDER BY id SKIP :skip LIMIT :limit",
                {
                    "project_id": project_id,
                    "item_ids": item_ids,
                    "skip": len(records),
                    "limit": self.CHUNK_PAGE,
                },
            )
            records.extend(self._activation_chunks(_in_project(project_id, page)))
            if len(page) < self.CHUNK_PAGE:
                return records

    def activation_chunks_for_items(
        self, project_id: str, item_ids: list[str]
    ) -> list[dict[str, Any]]:
        from .activation import NEIGHBOUR_LIMIT, SOURCE_LIMIT

        if not item_ids:
            return []
        removed = _removed_items(project_id)
        ids = list(dict.fromkeys(item_id for item_id in item_ids if item_id not in removed))[
            : SOURCE_LIMIT + NEIGHBOUR_LIMIT
        ]
        if not ids:
            return []
        item_params = {f"item{index}": item_id for index, item_id in enumerate(ids)}
        # Bound each index lookup before projecting text and vectors, so one
        # large source cannot crowd out the other activated items.
        selects = [
            f"(SELECT {self.CHUNK_FIELDS} FROM (SELECT FROM KnowledgeChunk "
            f"WHERE item_id=:{param} LIMIT :per_item) WHERE project_id=:project_id LIMIT :per_item)"
            for param in item_params
        ]
        selection = selects[0] if len(selects) == 1 else f"unionAll({', '.join(selects)})"
        rows = self.client.query(
            f"SELECT expand({selection}) LIMIT :limit",
            {
                **item_params,
                "project_id": project_id,
                "per_item": _ACTIVATION_CHUNKS_PER_ITEM,
                "limit": len(ids) * _ACTIVATION_CHUNKS_PER_ITEM,
            },
        )
        return self._activation_chunks(_without_removed(project_id, rows))

    def nearest_chunks(
        self, project_id: str, query_embedding: list[float], *, limit: int = 50
    ) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        dimensions = self._require_activation_dimensions()
        params: dict[str, Any] = {"project_id": project_id, "limit": limit}
        select = f"SELECT {self.CHUNK_FIELDS} FROM KnowledgeChunk WHERE project_id=:project_id"
        if not any(query_embedding):
            return self._activation_chunks(
                _without_removed(project_id, self.client.query(select + " LIMIT :limit", params))
            )
        if len(query_embedding) != dimensions:
            return []
        params.update(dimensions=dimensions, query_vector=query_embedding)
        rows = self._vector_neighbours(
            "KnowledgeChunk",
            "embedding",
            "embedding_dimensions",
            "distance," + self.CHUNK_FIELDS,
            params,
        )
        if len(rows) < limit or rows[-1]["distance"] > 1:
            zeros = self.client.query(
                select + " AND (embedding_dimensions IS NULL OR embedding_dimensions<>:dimensions "
                "OR embedding_has_norm=false) LIMIT :limit",
                params,
            )
            rows = [*rows, *({**row, "distance": 1.0} for row in zeros)]
            rows.sort(key=lambda row: row["distance"])
        return self._activation_chunks(
            _without_removed(
                project_id,
                [
                    {key: value for key, value in row.items() if key != "distance"}
                    for row in rows[:limit]
                ],
            )
        )

    def term_statistics(self, project_id: str, terms: list[str]) -> tuple[int, dict[str, int]]:
        params = {"project_id": project_id}
        total = self._activation_count("KnowledgeChunk", "", params)
        counts = {
            term: self._activation_count(
                "KnowledgeChunk",
                " AND activation_terms CONTAINS :term",
                {**params, "term": term},
            )
            for term in dict.fromkeys(term.casefold() for term in terms)
        }
        return total, counts

    def warm_indexes(self) -> int:
        """Prepare every project's index ahead of the first question; largest last
        so the small ones are ready soonest. Returns how many were prepared."""
        from app.core.database import rows

        if _activation_on():
            return 0  # nothing loads a whole project once activation serves answers

        projects = rows(
            "SELECT project_id, COUNT(*) AS n FROM knowledge_items GROUP BY project_id ORDER BY n"
        )
        prepared = 0
        for project in projects:
            try:
                self._prepared(project["project_id"])
            except ProjectTooLargeToIndex as exc:
                logger.warning("Not indexing in memory: %s", exc)
                continue
            prepared += 1
        return prepared

    def _load_traversal_nodes(
        self,
        project_id: str,
        limit: int = 100_000,
        id_pool: dict[str, str] | None = None,
    ) -> tuple[list[tuple[str, str, str]], set[str], bool]:
        """Load compact (id, type, searchable_text) tuples for graph traversal."""
        nodes: list[tuple[str, str, str]] = []
        active_types: set[str] = set()
        truncated = False

        for vertex_type, key in _PROJECT_EDGE_SOURCES:
            if vertex_type == "KnowledgeChunk":
                continue
            remaining = limit - len(nodes)
            if remaining <= 0:
                truncated = True
                break
            id_only = vertex_type in _TRAVERSAL_ID_ONLY_TYPES
            fields = "id" if id_only else _TRAVERSAL_SEED_FIELDS
            records = self.client.query(
                f"SELECT {fields} FROM {vertex_type} WHERE {key}=:project_id LIMIT :limit",
                {"project_id": project_id, "limit": remaining},
            )
            if not records:
                continue
            active_types.add(vertex_type)
            interned_type = sys.intern(vertex_type)
            for record in records:
                raw_id = str(record.get("id") or "")
                if not raw_id:
                    continue
                node_id = id_pool.setdefault(raw_id, raw_id) if id_pool is not None else raw_id
                searchable = "" if id_only else searchable_text(record)
                nodes.append((node_id, interned_type, searchable))
                if len(nodes) >= limit:
                    truncated = True
                    return nodes, active_types, truncated

        for shared_type, owner_type, rel in _SCOPED_SHARED_TYPES:
            if not truncated and owner_type not in active_types:
                continue
            records = self.client.query(
                f"SELECT DISTINCT id, name FROM (SELECT expand(out('{rel}')) "
                f"FROM {owner_type} WHERE project_id=:project_id) LIMIT 10000",
                {"project_id": project_id},
            )
            if not records:
                continue
            interned_type = sys.intern(shared_type)
            seen_shared: set[str] = set()
            for record in records:
                raw_id = str(record.get("id") or "")
                if not raw_id or raw_id in seen_shared:
                    continue
                seen_shared.add(raw_id)
                node_id = id_pool.setdefault(raw_id, raw_id) if id_pool is not None else raw_id
                nodes.append((node_id, interned_type, searchable_text(record)))
        return nodes, active_types, truncated

    def traverse_context(
        self,
        project_id: str,
        query: str,
        *,
        max_hops: int = 3,
        limit: int = 12,
    ) -> list[GraphEvidence]:
        if _activation_on():
            from .activated_traversal import traverse_activated

            return traverse_activated(self, project_id, query, max_hops=max_hops, limit=limit)
        prepared = self._prepared(project_id)
        built = False
        with prepared.graph_lock:
            if prepared.graph is None:
                built = True
                # Chunk records already live in prepared.records (without embeddings);
                # only non-chunk nodes and compact edges are cached in prepared.graph.
                id_pool: dict[str, str] = {}
                for record in prepared.records:
                    raw_id = record.get("id")
                    if raw_id:
                        chunk_id = str(raw_id)
                        id_pool.setdefault(chunk_id, chunk_id)
                nodes, active_types, truncated = self._load_traversal_nodes(
                    project_id, limit=100_000, id_pool=id_pool
                )
                if prepared.records:
                    active_types.add("KnowledgeChunk")
                edges = self._list_edges(
                    project_id,
                    limit=100_000,
                    vertex_types=None if truncated else active_types,
                    include_inbound_repo=False,
                    relationships=CONTEXT_RELATIONSHIPS,
                    compact=True,
                    id_pool=id_pool,
                )
                prepared.graph = (nodes, edges)
        if built:
            # The graph can outweigh the chunks; count it against the cache cap.
            project_indexes.rebalance()
        nodes, edges = prepared.graph
        chunk_ids = {str(record.get("id") or "") for record in prepared.records if record.get("id")}
        hits = find_traversal_hits(
            nodes,
            edges,
            query,
            max_hops=max_hops,
            limit=limit,
            chunk_ids=chunk_ids,
        )
        if not hits:
            return []
        hit_ids = {hit.chunk_id for hit in hits}
        chunks = {
            str(record.get("id") or ""): record
            for record in prepared.records
            if str(record.get("id") or "") in hit_ids
        }
        return evidence_from_hits(hits, chunks)

    def get_retrieval_trace(self, project_id: str, chunk_ids: list[str]) -> list[dict[str, Any]]:
        if not chunk_ids:
            return []
        try:
            if _activation_on():
                return self.client.query(
                    "SELECT @out.id AS chunk_id,@type AS relationship,@in.id AS target_id "
                    "FROM (SELECT expand(outE()) FROM (SELECT FROM KnowledgeChunk "
                    "WHERE id IN :chunk_ids LIMIT :seed_limit) WHERE project_id=:project_id) LIMIT :limit",
                    {
                        "project_id": project_id,
                        "chunk_ids": chunk_ids,
                        "seed_limit": len(chunk_ids),
                        "limit": _TRACE_EDGE_LIMIT,
                    },
                )
            result = self.client.query(
                "MATCH (c:KnowledgeChunk)-[r]->(n) WHERE c.project_id=$project_id AND c.id IN $chunk_ids "
                "RETURN c.id AS chunk_id, type(r) AS relationship, n.id AS target_id",
                {"project_id": project_id, "chunk_ids": chunk_ids},
                language="cypher",
            )
            return result
        except Exception:
            return [
                {"chunk_id": chunk_id, "relationship": "PROJECT_MEMORY", "target_id": project_id}
                for chunk_id in chunk_ids
            ]

    def count_nodes(self, project_id: str, node_type: str) -> int:
        if node_type not in PROJECT_SCOPED_VERTEX_TYPES:
            return super().count_nodes(project_id, node_type)
        records = self.client.query(
            f"SELECT count(*) AS count FROM {node_type} WHERE project_id=:project_id",
            {"project_id": project_id},
        )
        return int((records[0] if records else {}).get("count") or 0)

    def node_counts(self, project_id: str | None = None) -> dict[str, int]:
        counts: dict[str, int] = {}
        for vertex_type in VERTEX_TYPES:
            if project_id and vertex_type in PROJECT_SCOPED_VERTEX_TYPES:
                records = self.client.query(
                    f"SELECT count(*) AS count FROM {vertex_type} WHERE project_id=:project_id",
                    {"project_id": project_id},
                )
            elif project_id and vertex_type == "Project":
                records = self.client.query(
                    "SELECT count(*) AS count FROM Project WHERE id=:project_id",
                    {"project_id": project_id},
                )
            elif project_id:
                records = []
            else:
                records = self.client.query(f"SELECT count(*) AS count FROM {vertex_type}")
            value = int((records[0] if records else {}).get("count", 0) or 0)
            if value:
                counts[vertex_type] = value
        return counts

    def edge_counts(
        self, project_id: str | None = None, *, vertex_types: AbstractSet[str] | None = None
    ) -> dict[str, int]:
        if project_id:
            edges = self._list_edges(project_id, limit=5000, vertex_types=vertex_types)
            counts = Counter(edge["relationship"] for edge in edges)
            return dict(sorted(counts.items()))
        counts: dict[str, int] = {}
        for edge_type in EDGE_TYPES:
            records = self.client.query(f"SELECT count(*) AS count FROM {edge_type}")
            value = int((records[0] if records else {}).get("count", 0) or 0)
            if value:
                counts[edge_type] = value
        return counts

    def graph_summary(self, project_id: str) -> dict[str, Any]:
        nodes = self.node_counts(project_id)
        edges = self.edge_counts(project_id, vertex_types=set(nodes))
        services = self.client.query(
            "SELECT name,id FROM Service WHERE project_id=:project_id ORDER BY name LIMIT 100",
            {"project_id": project_id},
        )
        files = self.client.query(
            "SELECT path,filename,language,size,summary FROM File WHERE project_id=:project_id ORDER BY path LIMIT 200",
            {"project_id": project_id},
        )
        return {
            "project_id": project_id,
            "node_counts": nodes,
            "edge_counts": edges,
            "total_nodes": sum(nodes.values()),
            "total_edges": sum(edges.values()),
            "services": services,
            "files": files,
        }

    def stale_chunks(
        self, project_id: str, embedding_model: str, embedding_version: int, limit: int = 100_000
    ) -> list[dict[str, Any]]:
        """Filtered in the database, without embeddings: listing every chunk to
        check four fields loaded a 48k-chunk repository whole and had the worker
        killed for memory on each start (2026-12-02)."""
        records = self.client.query(
            "SELECT id,source_title,text,metadata_json,content_hash,context_window,"
            "embedding_model,embedding_version FROM KnowledgeChunk "
            "WHERE project_id=:project_id AND (content_hash IS NULL OR content_hash='' "
            "OR context_window IS NULL OR context_window='' OR embedding_model IS NULL "
            "OR embedding_model<>:model OR embedding_version IS NULL "
            "OR embedding_version<>:version) LIMIT :limit",
            {
                "project_id": project_id,
                "model": embedding_model,
                "version": embedding_version,
                "limit": limit,
            },
        )
        return [dict(record) for record in records]

    def _activation_pages(
        self, node_type: str, fields: str, pending: str
    ) -> Iterator[list[dict[str, Any]]]:
        counted = self.client.query(f"SELECT count(*) AS n FROM {node_type} WHERE {pending}")
        total = int(counted[0].get("n") or 0) if counted else 0
        if not total:
            return
        done = 0
        # Page by record id: ArcadeDB fails range scans on the unique `id`
        # index ("convertedKeys" is null). A RID only binds as a string, so it
        # is validated and inlined. The sorted page selects RIDs alone; sorting
        # rows with their vectors materialized every pending row and timed out.
        after = ""
        while True:
            activity.wait_for_answers(settings.connector_sync_yield_to_answers_seconds)
            started = monotonic()
            rids = [
                str(row["rid"])
                for row in self.client.query(
                    f"SELECT @rid AS rid FROM {node_type} "
                    f"WHERE {after}{pending} ORDER BY @rid LIMIT :limit",
                    {"limit": self.ACTIVATION_BACKFILL_BATCH},
                )
            ]
            if not rids:
                return
            if not all(_RID_RE.fullmatch(rid) for rid in rids):
                raise ArcadeDBError("unexpected record id in activation backfill page")
            page = self.client.query(
                f"SELECT @rid AS rid,id,project_id,{fields} FROM [{','.join(rids)}] WHERE {pending}"
            )
            if page:
                yield page
            done += len(page)
            logger.info("ArcadeDB activation backfill %s %d / %d", node_type, done, total)
            # Rest at least as long as the page took: when ArcadeDB slows down
            # (garbage collection near its heap limit) the backfill backs off.
            sleep(max(self.ACTIVATION_BACKFILL_PAUSE, monotonic() - started))
            if len(rids) < self.ACTIVATION_BACKFILL_BATCH:
                return
            after = f"@rid>{rids[-1]} AND "

    def _refresh_activation_item(self, project_id: str, item_id: str, revision: str | None) -> None:
        """Summarize one indexed source in pages, with a revision check at writeback."""
        params = {"project_id": project_id, "item_id": item_id}
        terms: set[str] = set()
        windows: set[str] = set()
        total = vector_count = 0
        summed: list[float] = []
        while True:
            page = self.client.query(
                f"SELECT {_EMBEDDING_PROJECTION}, search_terms, context_window "
                "FROM KnowledgeChunk WHERE item_id=:item_id AND project_id=:project_id "
                "ORDER BY @rid SKIP :offset LIMIT :limit",
                {**params, "offset": total, "limit": self.ACTIVATION_BACKFILL_BATCH},
            )
            total += len(page)
            for chunk in page:
                terms.update(term.casefold() for term in decode_terms(chunk.get("search_terms")))
                if window := chunk.get("context_window"):
                    windows.add(window)
                embedding = _read_embedding(chunk.get("embedding"))
                if not summed:
                    summed = [0.0] * len(embedding)
                if embedding and len(embedding) == len(summed):
                    summed = [left + right for left, right in zip(summed, embedding, strict=True)]
                    vector_count += 1
            if len(page) < self.ACTIVATION_BACKFILL_BATCH:
                break

        centroid = [value / vector_count for value in summed] if vector_count else []
        indexable = len(centroid) == self._activation_dimensions
        # The chunk transaction dirties the item. A slower refresh must never
        # overwrite a summary from a newer writer. Failed refreshes stay dirty
        # and are retried by the startup backfill.
        expected = "activation_revision=:revision" if revision else "activation_revision IS NULL"
        self._write(
            "UPDATE KnowledgeItem SET centroid=:centroid, centroid_dimensions=:dimensions, "
            "centroid_has_norm=:has_norm, search_terms=:terms, context_windows=:windows, "
            "activation_chunk_count=:n, activation_indexed_revision=:revision "
            f"WHERE id=:item_id AND project_id=:project_id AND {expected}",
            {
                **params,
                "centroid": centroid if indexable else None,
                "dimensions": len(centroid),
                "has_norm": indexable and any(centroid),
                "terms": sorted(terms),
                "windows": sorted(windows),
                "n": total,
                "revision": revision,
            },
        )

    def backfill_activation(self) -> int:
        """Upgrade legacy vector storage and materialize missing source features."""
        dimensions = self._activation_dimensions
        if dimensions is None:
            return 0
        converted = 0
        for page in self._activation_pages(
            "KnowledgeChunk",
            f"{_EMBEDDING_PROJECTION},search_terms",
            "embedding_dimensions IS NULL",
        ):
            with self.batch():
                for chunk in page:
                    fields = _chunk_activation_fields(
                        {
                            "embedding": chunk.get("embedding"),
                            "search_terms": chunk.get("search_terms"),
                        },
                        dimensions,
                    )
                    self._write(
                        "UPDATE KnowledgeChunk SET embedding=:embedding, "
                        "unindexed_embedding=:unindexed_embedding, embedding_dimensions=:embedding_dimensions, "
                        "embedding_has_norm=:embedding_has_norm, activation_terms=:activation_terms "
                        "WHERE id=:id AND project_id=:project_id AND embedding_dimensions IS NULL",
                        {**fields, "id": chunk["id"], "project_id": chunk["project_id"]},
                    )
            converted += len(page)
        self.client.command(vector_index_command("KnowledgeChunk", "embedding", dimensions))
        if not self._index_width_matches("KnowledgeChunk[embedding]", dimensions):
            self._activation_dimensions = None
            return 0

        upgraded = 0
        for page in self._activation_pages(
            "KnowledgeItem",
            "source_type,metadata_json,activation_revision",
            "(activation_chunk_count IS NULL OR (activation_revision IS NOT NULL AND "
            "(activation_indexed_revision IS NULL OR activation_indexed_revision<>activation_revision)))",
        ):
            with self.batch():
                for item in page:
                    params = {"item_id": item["id"], "project_id": item["project_id"]}
                    thread_key = _thread_key(item)
                    if thread_key:
                        self._write(
                            "UPDATE KnowledgeItem SET thread_key=:thread_key WHERE id=:item_id "
                            "AND project_id=:project_id AND thread_key IS NULL",
                            {**params, "thread_key": thread_key},
                        )
                    self._refresh_activation_item(
                        item["project_id"], item["id"], item.get("activation_revision")
                    )
            upgraded += len(page)
        if converted or upgraded:
            self._rebuild_activation_indexes()
        return upgraded

    def _rebuild_activation_indexes(self) -> None:
        """Rebuild the activation lookup indexes after a bulk backfill.

        In production (ArcadeDB 26.5.1) these indexes went stale after a
        backfill whose commits timed out: a project with 3,191 indexed chunks
        counted 0 through the index, and an equality on the boolean key threw
        BufferUnderflowException. A rebuild takes about a second each.
        """
        for name in ACTIVATION_LOOKUP_INDEXES:
            try:
                self.client.command(f"REBUILD INDEX `{name}`")
            except ArcadeDBError:
                logger.exception("ArcadeDB could not rebuild %s", name)
        logger.info("ArcadeDB activation indexes rebuilt")

    def _delete_repairing_indexes(self, command: str, params: dict | None = None) -> None:
        """Run a RID delete; on a stale-index error, rebuild the indexes and retry once."""
        try:
            self.client.command(command, params)
        except ArcadeDBError as exc:
            if isinstance(exc, ArcadeDBUnavailable) or not any(
                marker in str(exc) for marker in _STALE_INDEX_ERRORS
            ):
                raise
            logger.warning("ArcadeDB RID delete hit a stale index; rebuilding: %s", exc)
            self._rebuild_activation_indexes()
            self.client.command(command, params)

    INDEX_DRIFT_SAMPLE = 5000

    def repair_index_drift(self, project_ids: list[str]) -> list[str]:
        """Rebuild the knowledge indexes if a project-scoped lookup returns other records.

        Returns the projects whose lookups drifted. A rebuild of 14 indexes over
        16k chunks took ~15 s in production on 2026-12-11.
        """
        drifted = []
        for project_id in project_ids:
            for node_type in ("KnowledgeChunk", "KnowledgeItem"):
                rows = self.client.query(
                    f"SELECT project_id FROM {node_type} WHERE project_id=:project_id "
                    "LIMIT :limit",
                    {"project_id": project_id, "limit": self.INDEX_DRIFT_SAMPLE},
                )
                if any(row.get("project_id") != project_id for row in rows):
                    drifted.append(project_id)
                    break
        if drifted:
            logger.error("ArcadeDB index drift in %s; rebuilding knowledge indexes", drifted)
            for node_type in ("KnowledgeChunk", "KnowledgeItem"):
                for index in self.client.query(
                    f"SELECT name FROM schema:indexes WHERE typeName='{node_type}'"
                ):
                    name = str(index.get("name") or "")
                    if not name.startswith(f"{node_type}["):
                        continue
                    try:
                        self.client.command(f"REBUILD INDEX `{name}`")
                    except ArcadeDBError:
                        logger.exception("ArcadeDB could not rebuild %s", name)
        return drifted

    def collect_removed_chunks(self) -> int:
        """Free the chunks of deleted sources in small batches; returns chunks freed."""
        from app.core.database import connect, rows

        freed = 0
        touched: set[str] = set(_DRIFT_SUSPECTS)
        _DRIFT_SUSPECTS.clear()
        for pending in rows(
            "SELECT project_id,item_id FROM graph_pending_deletes ORDER BY created_at"
        ):
            while True:
                activity.wait_for_answers(settings.connector_sync_yield_to_answers_seconds)
                started = monotonic()
                rids = self._owned_chunk_rids(
                    pending["project_id"], pending["item_id"], self.CHUNK_DELETE_BATCH
                )
                if not rids:
                    break
                self._delete_repairing_indexes(f"DELETE FROM [{','.join(rids)}]")
                freed += len(rids)
                touched.add(pending["project_id"])
                logger.info(
                    "ArcadeDB freed %d chunks of removed item %s", len(rids), pending["item_id"]
                )
                sleep(max(self.ACTIVATION_BACKFILL_PAUSE, monotonic() - started))
            with connect() as conn:
                conn.execute(
                    "DELETE FROM graph_pending_deletes WHERE project_id=? AND item_id=?",
                    (pending["project_id"], pending["item_id"]),
                )
        if touched:
            # Deletes are what leave stale index entries behind (see _in_project).
            self.repair_index_drift(sorted(touched))
        return freed

    def _owned_chunk_rids(self, project_id: str, item_id: str, limit: int) -> list[str]:
        """RIDs of this item's chunks, checked against each record's own values.

        A stale index can answer a project-scoped query with another project's
        records; deleting those would destroy someone else's data.
        """
        rows = self.client.query(
            "SELECT @rid AS rid, project_id, item_id FROM KnowledgeChunk "
            "WHERE project_id=:project_id AND item_id=:item_id LIMIT :limit",
            {"project_id": project_id, "item_id": item_id, "limit": limit},
        )
        rids = [
            str(row["rid"])
            for row in rows
            if row.get("project_id") == project_id and row.get("item_id") == item_id
        ]
        if len(rids) < len(rows):
            _DRIFT_SUSPECTS.add(project_id)
            logger.error(
                "ArcadeDB returned %d foreign chunks for %s/%s; skipped them",
                len(rows) - len(rids),
                project_id,
                item_id,
            )
        if not all(_RID_RE.fullmatch(rid) for rid in rids):
            raise ArcadeDBError("unexpected record id in chunk delete batch")
        return rids

    def list_nodes(
        self,
        project_id: str,
        node_type: str | None = None,
        limit: int = 200,
        exclude: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        # Typed knowledge listings are also used by the legacy index sanitizer.
        # A smaller implicit limit would silently leave some records unscrubbed.
        if _activation_on() and node_type not in {"KnowledgeItem", "KnowledgeChunk"}:
            limit = min(limit, _GRAPH_LIST_LIMIT)
        types = [node_type] if node_type else PROJECT_SCOPED_VERTEX_TYPES
        if exclude:
            types = [vertex_type for vertex_type in types if vertex_type not in exclude]
        output: list[dict[str, Any]] = []
        for vertex_type in types:
            if vertex_type not in VERTEX_TYPES:
                continue
            remaining = limit - len(output)
            if vertex_type == "Project":
                records = self.client.query(
                    "SELECT FROM Project WHERE id=:project_id LIMIT :limit",
                    {"project_id": project_id, "limit": remaining},
                )
            else:
                fields = (
                    f"*, {_EMBEDDING_PROJECTION}, null AS unindexed_embedding "
                    if vertex_type == "KnowledgeChunk"
                    else ""
                )
                records = self.client.query(
                    f"SELECT {fields}FROM {vertex_type} WHERE project_id=:project_id LIMIT :limit",
                    {"project_id": project_id, "limit": remaining},
                )
            for record in records:
                record = dict(record)
                if vertex_type == "KnowledgeChunk":
                    record.pop("unindexed_embedding", None)
                record["node_type"] = vertex_type
                output.append(record)
                if len(output) >= limit:
                    return output
        return output

    def _list_edges(
        self,
        project_id: str,
        edge_type: str | None = None,
        limit: int = 200,
        *,
        vertex_types: AbstractSet[str] | None = None,
        include_inbound_repo: bool = True,
        relationships: AbstractSet[str] | None = None,
        compact: bool = False,
        id_pool: dict[str, str] | None = None,
    ) -> list[Any]:
        """Edges touching the project's vertices, walked out via indexed project_id."""
        if edge_type and edge_type not in EDGE_TYPES:
            return []
        if limit <= 0:
            return []
        if _activation_on():
            limit = min(limit, _GRAPH_LIST_LIMIT)

        if vertex_types is not None:
            sources = [(vt, key) for vt, key in _PROJECT_EDGE_SOURCES if vt in vertex_types]
        else:
            sources = list(_PROJECT_EDGE_SOURCES)

        output: list[Any] = []
        seen: set[str] = set()
        for vertex_type, key in sources:
            remaining = limit - len(output)
            if remaining <= 0:
                break
            if edge_type == "ORG_HAS_REPO" and vertex_type == "Repository":
                expand = "inE('ORG_HAS_REPO')"
            elif edge_type:
                expand = f"outE('{edge_type}')"
            elif vertex_type == "Repository" and include_inbound_repo:
                expand = "bothE()"
            else:
                expand = "outE()"
            query_limit = 2 * remaining if expand == "bothE()" else remaining
            records = self.client.query(
                "SELECT @rid AS rid, @type AS relationship, @out.id AS from_id, "
                f"@in.id AS to_id FROM (SELECT expand({expand}) FROM {vertex_type} "
                f"WHERE {key}=:project_id) LIMIT :limit",
                {"project_id": project_id, "limit": query_limit},
            )
            for record in records:
                rid = str(record.get("rid") or "")
                if rid:
                    if rid in seen:
                        continue
                    seen.add(rid)
                relationship = str(record.get("relationship") or "")
                if relationships is not None and relationship not in relationships:
                    continue
                if compact:
                    from_id = str(record.get("from_id") or "")
                    to_id = str(record.get("to_id") or "")
                    if not from_id or not to_id:
                        continue
                    if id_pool is not None:
                        from_id = id_pool.get(from_id, from_id)
                        to_id = id_pool.get(to_id, to_id)
                    output.append((from_id, to_id, sys.intern(relationship)))
                else:
                    output.append(
                        {
                            "relationship": record.get("relationship"),
                            "from_id": record.get("from_id"),
                            "to_id": record.get("to_id"),
                        }
                    )
                if len(output) >= limit:
                    return output
        return output

    def list_edges(
        self, project_id: str, edge_type: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Edges touching the project's vertices (and the project itself).

        Walked out from the project's vertices, which are indexed by project_id.
        Using outE() avoids visiting intra-project edges from both endpoints.
        """
        return self._list_edges(project_id, edge_type=edge_type, limit=limit)

    def service_graph(self, project_id: str, service_name: str) -> dict[str, Any]:
        service_id = f"{project_id}:{service_name}"
        nodes = [
            node
            for node in self.list_nodes(project_id, "Service", 200)
            if node.get("id") == service_id or node.get("name") == service_name
        ]
        edges = [
            edge
            for edge in self.list_edges(project_id, limit=1000)
            if service_id in {edge.get("from_id"), edge.get("to_id")}
        ]
        evidence = self.retrieve_context(project_id, service_name, service_name, limit=12)
        return {
            "project_id": project_id,
            "service_name": service_name,
            "nodes": nodes,
            "edges": edges,
            "evidence": [
                {
                    "chunk_id": item.chunk_id,
                    "source_type": item.source_type,
                    "source_title": item.source_title,
                    "source_url": item.source_url,
                    "snippet": item.text[:360],
                    "confidence": item.metadata.get("retrieval_confidence", 0),
                }
                for item in evidence
            ],
        }

    def file_graph(self, project_id: str, path: str) -> dict[str, Any]:
        file_id = f"file:{project_id}:{path}"
        nodes = [
            node
            for node in self.list_nodes(project_id, "File", 500)
            if node.get("id") == file_id or node.get("path") == path
        ]
        edges = [
            edge
            for edge in self.list_edges(project_id, limit=1000)
            if file_id in {edge.get("from_id"), edge.get("to_id")}
        ]
        return {"project_id": project_id, "path": path, "nodes": nodes, "edges": edges}

    def reset(self) -> None:
        for vertex_type in reversed(VERTEX_TYPES):
            self.client.command(f"DELETE FROM {vertex_type}")
