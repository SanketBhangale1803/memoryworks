"""Project-scoped graph traversal from HCAG's activated evidence."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from . import activation
from .arcade_client import ArcadeDBError
from .arcadedb_store import _RID_RE, _without_removed
from .base import GraphEvidence
from .project_index import project_version
from .traversal import CONTEXT_RELATIONSHIPS, TraversalHit, evidence_from_hits, find_traversal_hits

if TYPE_CHECKING:
    from .arcadedb_store import ArcadeDBGraphStore

logger = logging.getLogger(__name__)

MAX_HOPS = 3
FRONTIER_LIMIT = 200
NODE_LIMIT = 2_000
# Parallel edges and edges back to visited vertices can outnumber new vertices.
EDGE_ROWS_PER_HOP = 2_000
_EDGES_PER_HIT = 16
_SEEDS_PER_WALK = 24  # find_traversal_hits caps the number of starting nodes.
_RELATIONSHIPS_SQL = ",".join(f"'{name}'" for name in sorted(CONTEXT_RELATIONSHIPS))


def traverse_activated(
    store: ArcadeDBGraphStore, project_id: str, query: str, *, max_hops: int, limit: int
) -> list[GraphEvidence]:
    if max_hops <= 0 or limit <= 0:
        return []
    max_hops = min(max_hops, MAX_HOPS)
    candidates, trace = activation.activate(
        store, project_id, query, project_version=str(project_version(project_id))
    )
    item_ids = list(dict.fromkeys([*(item_id for item_id, _ in trace.sources), *trace.neighbours]))
    chunk_ids = list(dict.fromkeys(str(chunk["id"]) for chunk in candidates if chunk.get("id")))
    seed_limit = min(FRONTIER_LIMIT, NODE_LIMIT)
    if len(item_ids) + len(chunk_ids) > seed_limit:
        logger.info(
            "HCAG traversal seed frontier capped for project %s at %d", project_id, seed_limit
        )
    seeds = _seed_vertices(store, project_id, "KnowledgeItem", item_ids[:seed_limit])
    seeds.update(
        _seed_vertices(store, project_id, "KnowledgeChunk", chunk_ids[: seed_limit - len(seeds)])
    )

    nodes = seeds.copy()
    edges: dict[tuple[str, str, str], None] = {}
    frontier = list(seeds)
    # High-degree services and windows can exhaust the answer's row budget
    # even when they add few vertices. Keep headroom at each hop for evidence.
    edge_limit = min(EDGE_ROWS_PER_HOP, max(FRONTIER_LIMIT, limit * _EDGES_PER_HIT))
    for hop in range(1, max_hops + 1):
        if not frontier:
            break
        if len(frontier) > FRONTIER_LIMIT:
            logger.info(
                "HCAG traversal frontier capped for project %s at %d before hop %d",
                project_id,
                FRONTIER_LIMIT,
                hop,
            )
        rows = _incident_edges(store, project_id, frontier[:FRONTIER_LIMIT], edge_limit)
        if len(rows) == edge_limit:
            logger.info(
                "HCAG traversal edge rows capped for project %s at %d on hop %d",
                project_id,
                edge_limit,
                hop,
            )

        frontier = []
        for row in rows:
            endpoints = {
                row[f"{side}_rid"]: (row[f"{side}_id"], row[f"{side}_type"])
                for side in ("from", "to")
            }
            new = {rid: node for rid, node in endpoints.items() if rid not in nodes}
            if len(nodes) + len(new) > NODE_LIMIT:
                continue
            nodes.update(new)
            # Evidence chunks reached along a path are leaves in the shared walker.
            frontier.extend(rid for rid, (_, kind) in new.items() if kind != "KnowledgeChunk")
            edges[(row["from_id"], row["to_id"], row["relationship"])] = None
        if len(nodes) >= NODE_LIMIT:
            logger.info("HCAG traversal nodes capped for project %s at %d", project_id, NODE_LIMIT)
            break

    hits = _find_hits(seeds, nodes, list(edges), query, max_hops=max_hops, limit=limit)
    if not hits:
        return []
    records = store.client.query(
        "SELECT id,text,source_type,source_title,source_url,service_names,metadata_json,item_id "
        "FROM (SELECT FROM KnowledgeChunk WHERE id IN :ids) "
        "WHERE project_id=:project_id LIMIT :limit",
        {"project_id": project_id, "ids": [hit.chunk_id for hit in hits], "limit": len(hits)},
    )
    return evidence_from_hits(
        hits, {row["id"]: row for row in _without_removed(project_id, records)}
    )


def _seed_vertices(
    store: ArcadeDBGraphStore, project_id: str, kind: str, ids: list[str]
) -> dict[str, tuple[str, str]]:
    if not ids:
        return {}
    # The inner lookup uses the unique ID index. Scope the resolved records
    # separately so the planner doesn't choose the project index instead.
    rows = store.client.query(
        "SELECT @rid AS rid,id,@type AS node_type "
        f"FROM (SELECT FROM {kind} WHERE id IN :ids) "
        "WHERE project_id=:project_id LIMIT :limit",
        {"project_id": project_id, "ids": ids, "limit": len(ids)},
    )
    by_id = {row["id"]: row for row in rows}
    return {
        by_id[node_id]["rid"]: (node_id, by_id[node_id]["node_type"])
        for node_id in ids
        if node_id in by_id
    }


def _incident_edges(
    store: ArcadeDBGraphStore, project_id: str, frontier: list[str], limit: int
) -> list[dict[str, Any]]:
    if not all(_RID_RE.fullmatch(rid) for rid in frontier):
        raise ArcadeDBError("unexpected record ID in activated traversal frontier")
    # bothE reads outbound and inbound adjacency directly from these RIDs.
    return store.client.query(
        "SELECT @out AS from_rid,@out.id AS from_id,@out.@type AS from_type, "
        "@in AS to_rid,@in.id AS to_id,@in.@type AS to_type,@type AS relationship "
        f"FROM (SELECT expand(bothE({_RELATIONSHIPS_SQL})) FROM [{','.join(frontier)}] "
        "WHERE project_id=:project_id OR (@type='Project' AND id=:project_id)) "
        "WHERE (@out.project_id=:project_id OR (@out.@type='Project' AND @out.id=:project_id)) "
        "AND (@in.project_id=:project_id OR (@in.@type='Project' AND @in.id=:project_id)) "
        "LIMIT :limit",
        {"project_id": project_id, "limit": limit},
    )


def _find_hits(
    seeds: dict[str, tuple[str, str]],
    nodes: dict[str, tuple[str, str]],
    edges: list[tuple[str, str, str]],
    query: str,
    *,
    max_hops: int,
    limit: int,
) -> list[TraversalHit]:
    if not edges:
        return []
    seed_types = dict(seeds.values())
    chunk_ids = {node_id for node_id, kind in nodes.values() if kind == "KnowledgeChunk"}
    context = [(node_id, kind, "") for node_id, kind in nodes.values()]
    # HCAG has already matched the roots to the query. Present them to the
    # shared lexical walker as eligible seeds, keeping their real types for evidence.
    roots = [(node_id, "Source", query.casefold()) for node_id in seed_types]
    best: dict[str, TraversalHit] = {}
    for start in range(0, len(roots), _SEEDS_PER_WALK):
        hits = find_traversal_hits(
            context + roots[start : start + _SEEDS_PER_WALK],
            edges,
            query,
            max_hops=max_hops,
            limit=limit,
            chunk_ids=chunk_ids,
        )
        for hit in hits:
            previous = best.get(hit.chunk_id)
            if previous is None or hit.score > previous.score:
                best[hit.chunk_id] = replace(hit, seed_type=seed_types[hit.seed_id])
    return sorted(best.values(), key=lambda hit: hit.score, reverse=True)[:limit]
