"""Answer "what has DeepSeek been working on?" from the work ledger.

A worker's activity is not in any document. It is in Memory Work items
(objective tagged ``[DeepSeek]`` or ``worker='DeepSeek'``) and in the outcomes
workers report after a briefing (``record_orgmemory_outcome``). This lane reads
those records directly, so the answer lists real tasks with their status
instead of guessing from files that only mention the name.

The same records back the team activity feed (``GET /api/work/activity`` and
``orgmemory_worker_activity``). That view needs pagination and per-worker
counts, which the question lane does not, so both share the two queries below
rather than keeping separate copies of the visibility rules.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any

from app.core.database import rows
from app.governance import ScopeService
from app.graph.base import GraphEvidence

ACTIVITY_RE = re.compile(
    r"\b(?:working on|worked on|work(?:ing)? (?:items?|history)|been doing|been up to|"
    r"assigned|tasks?|progress|finished|completed|shipped|done)\b",
    re.IGNORECASE,
)
_STOPWORDS = frozenset(
    "a an and are as at be been by can did do does doing done for from has have how i in "
    "is it its me my of on or show tell that the their them this to was we what when "
    "where which who why will with you your about been working worked work works "
    "assigned task tasks progress finished completed shipped up lately recently "
    "last today yesterday week".split()
)
ITEM_LIMIT = 10
OUTCOME_LIMIT = 10
TEXT_LIMIT = 400
# The feed caps a page, not the ledger; the question lane keeps its smaller lists.
ACTIVITY_LIMIT = 200
SCAN_LIMIT = 5000
CLOSED_WORK_STATUSES = frozenset({"completed", "failed", "cancelled", "rejected"})
WORKER_OUTCOMES = frozenset({"succeeded", "partial", "failed"})
_WORKER_TAG_RE = re.compile(r"^\s*\[([^\]\n]{1,80})\]")


def activity_subjects(query: str) -> list[str]:
    """Candidate worker names in an activity question, or [] if it is not one."""
    if not ACTIVITY_RE.search(query):
        return []
    return sorted(
        {
            word
            for word in re.findall(r"[a-z0-9][a-z0-9_.-]{1,}", query.casefold())
            if word not in _STOPWORDS
        }
    )


def _clip(text: str) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= TEXT_LIMIT else text[: TEXT_LIMIT - 1].rstrip() + "…"


def _names(subject: str, name: str) -> bool:
    """The worker or actor field names this subject ("DeepSeek", "DeepSeek V4.1")."""
    return len(subject) >= 3 and bool(
        re.search(rf"(?<![\w-]){re.escape(subject)}(?![\w-])", str(name or "").casefold())
    )


def _tagged(subject: str, text: str) -> bool:
    """The objective or task carries the worker tag, e.g. "[DeepSeek] ..."."""
    return f"[{subject}]" in str(text or "").casefold()


def _worker_tag(text: str) -> str:
    """The leading worker tag, without brackets: "[DeepSeek V4] ..." -> "DeepSeek V4"."""
    match = _WORKER_TAG_RE.match(str(text or ""))
    return " ".join(match.group(1).split()) if match else ""


def _worker_labels(kind: str, record: dict[str, Any]) -> list[str]:
    """Every name this record attributes the work to, in display spelling."""
    labels: list[str] = []
    seen: set[str] = set()

    def add(value: Any) -> None:
        label = " ".join(str(value or "").split())
        key = label.casefold()
        if label and key not in seen:
            seen.add(key)
            labels.append(label)

    if kind == "work":
        add(record.get("worker"))
        add(_worker_tag(record.get("objective") or ""))
    else:
        add(record.get("actor"))
        add(_worker_tag(record.get("task") or ""))
    return labels


def _matches_worker(subject: str, labels: list[str], text: str) -> bool:
    """Case-insensitive match against the field, a tag, or a versioned name.

    ``_names`` requires a whole word boundary, so "DeepSeek" matches
    "DeepSeek V4.1 Flash" without matching "DeepSeekish".
    """
    if _tagged(subject, text):
        return True
    return any(label.casefold() == subject or _names(subject, label) for label in labels)


def _utc(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _parse_since(value: str) -> datetime | None:
    raw = " ".join(str(value or "").split())
    if not raw:
        return None
    parsed = _utc(raw)
    if parsed is None:
        raise ValueError("since must be an ISO 8601 date or datetime, e.g. 2026-12-01")
    return parsed


def _work_query(
    project_ids: list[str],
    allowed_team_ids: list[str] | None = None,
    *,
    worker: str = "",
    limit: int = SCAN_LIMIT,
) -> list[dict[str, Any]]:
    """Visible Memory Work rows with their latest event, newest first."""
    scopes = ScopeService()
    project_set = set(project_ids)
    project_sql, project_params = scopes.ids_sql("w.project_id", project_set)
    visible_sql, visible_params = scopes.work_visibility_sql(allowed_team_ids, project_set)
    clauses = [project_sql, visible_sql]
    params: list[Any] = [*project_params, *visible_params]
    if worker:
        # A superset of the exact match below; SQL LIKE keeps the scan bounded
        # while Python still applies the word-boundary rules.
        like = f"%{worker}%"
        clauses.append("(w.worker LIKE ? OR w.objective LIKE ?)")
        params.extend((like, like))
    params.append(max(1, int(limit)))
    return rows(
        "SELECT w.id,w.project_id,w.objective,w.status,w.worker,w.created_at,w.updated_at,"
        "e.summary AS last_summary,e.event_type AS last_event_type,"
        "e.created_at AS last_event_at FROM memory_work w "
        "LEFT JOIN memory_work_events e ON e.id=("
        "SELECT x.id FROM memory_work_events x WHERE x.work_id=w.id "
        "ORDER BY x.created_at DESC,x.id DESC LIMIT 1) "
        f"WHERE {' AND '.join(clauses)} ORDER BY w.updated_at DESC LIMIT ?",
        tuple(params),
    )


def _outcome_query(
    project_ids: list[str],
    allowed_team_ids: list[str] | None = None,
    *,
    worker: str = "",
    limit: int = SCAN_LIMIT,
) -> list[dict[str, Any]]:
    """Visible reported outcomes joined to their task and action, newest first."""
    scopes = ScopeService()
    project_sql, project_params = scopes.ids_sql("context_events.project_id", set(project_ids))
    visible_sql, visible_params = scopes.context_visibility_sql(allowed_team_ids)
    clauses = [project_sql, visible_sql]
    params: list[Any] = [*project_params, *visible_params]
    if worker:
        like = f"%{worker}%"
        clauses.append("(a.actor LIKE ? OR context_events.query LIKE ?)")
        params.extend((like, like))
    params.append(max(1, int(limit)))
    return rows(
        "SELECT o.id,o.outcome,o.reason,o.observed_at,a.action_type,a.target,a.actor,"
        "context_events.query AS task,context_events.project_id AS project_id "
        "FROM outcome_events o "
        "JOIN context_events ON context_events.id=o.context_event_id "
        "LEFT JOIN action_events a ON a.id=o.action_event_id "
        f"WHERE {' AND '.join(clauses)} ORDER BY o.observed_at DESC LIMIT ?",
        tuple(params),
    )


def _work_items(
    project_ids: list[str], subjects: list[str], allowed_team_ids: list[str] | None
) -> list[dict[str, Any]]:
    found = []
    for record in _work_query(project_ids, allowed_team_ids, limit=200):
        if not any(
            _names(subject, record["worker"]) or _tagged(subject, record["objective"])
            for subject in subjects
        ):
            continue
        found.append(
            {
                "id": record["id"],
                "project_id": record["project_id"],
                "objective": record["objective"],
                "status": record["status"],
                "worker": record["worker"],
                "created_at": record["created_at"],
                "updated_at": record["updated_at"],
                "last_event": record.get("last_summary") or "",
            }
        )
        if len(found) >= ITEM_LIMIT:
            break
    return found


def _outcomes(
    project_ids: list[str],
    subjects: list[str],
    allowed_team_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    found = []
    for record in _outcome_query(project_ids, allowed_team_ids, limit=300):
        if any(
            _tagged(subject, record["task"]) or _names(subject, record["actor"] or "")
            for subject in subjects
        ):
            found.append(record)
        if len(found) >= OUTCOME_LIMIT:
            break
    return found


def _work_item(record: dict[str, Any]) -> dict[str, Any]:
    latest = (
        {
            "summary": record.get("last_summary") or "",
            "event_type": record.get("last_event_type") or "",
            "created_at": record.get("last_event_at") or "",
        }
        if record.get("last_summary")
        else None
    )
    return {
        "kind": "work",
        "id": record["id"],
        "project_id": record["project_id"],
        "objective": record["objective"],
        "status": record["status"],
        "worker": record.get("worker") or "",
        "workers": _worker_labels("work", record),
        "created_at": record["created_at"],
        "updated_at": record["updated_at"],
        "latest_event": latest,
    }


def _outcome_item(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": "outcome",
        "id": record["id"],
        "project_id": record["project_id"],
        "task": record["task"],
        "action": record.get("action_type") or "",
        "outcome": record["outcome"],
        "reason": record.get("reason") or "",
        "target": record.get("target") or "",
        "actor": record.get("actor") or "",
        "workers": _worker_labels("outcome", record),
        "observed_at": record["observed_at"],
    }


def _sort_key(item: dict[str, Any]) -> tuple[datetime, str, str]:
    stamp = item["updated_at"] if item["kind"] == "work" else item["observed_at"]
    return (_utc(stamp) or datetime.min.replace(tzinfo=UTC), item["kind"], item["id"])


def _worker_counts(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Per-worker tally over the whole filtered feed, not just the page."""
    totals: dict[str, dict[str, Any]] = {}
    for item in items:
        for label in item["workers"]:
            key = label.casefold()
            entry = totals.get(key)
            if entry is None:
                entry = totals[key] = {
                    "worker": label,
                    "succeeded": 0,
                    "partial": 0,
                    "failed": 0,
                    "open_work": 0,
                    "work_items": 0,
                    "outcomes": 0,
                }
            if item["kind"] == "work":
                entry["work_items"] += 1
                if item["status"] not in CLOSED_WORK_STATUSES:
                    entry["open_work"] += 1
                elif item["status"] == "failed":
                    entry["failed"] += 1
            else:
                entry["outcomes"] += 1
                if item["outcome"] in WORKER_OUTCOMES:
                    entry[item["outcome"]] += 1
    return sorted(totals.values(), key=lambda entry: entry["worker"].casefold())


def activity_timeline(
    project_ids: list[str],
    *,
    worker: str = "",
    since: str = "",
    limit: int = 20,
    offset: int = 0,
    allowed_team_ids: list[str] | None = None,
) -> dict[str, Any]:
    """A workspace-visible team feed: Memory Work and reported outcomes, newest first.

    ``worker`` matches the ``worker`` field, a leading ``[Tag]``, or an outcome
    actor, so "DeepSeek" also finds "DeepSeek V4.1 Flash" and ``[DeepSeek]``.
    Counts cover every matching item; ``items`` is only the requested page.
    """
    requested_worker = " ".join(str(worker or "").split())
    subject = requested_worker.casefold()
    cutoff = _parse_since(since)
    limit = max(1, min(int(limit), ACTIVITY_LIMIT))
    offset = max(0, int(offset))
    page: dict[str, Any] = {
        "worker": requested_worker,
        "since": str(since or "").strip(),
        "limit": limit,
        "offset": offset,
    }
    if not project_ids:
        return {**page, "count": 0, "total": 0, "has_more": False, "workers": [], "items": []}

    items: list[dict[str, Any]] = []
    for record in _work_query(project_ids, allowed_team_ids, worker=subject):
        labels = _worker_labels("work", record)
        if subject and not _matches_worker(subject, labels, record["objective"]):
            continue
        if cutoff and not _on_or_after(record["updated_at"], cutoff):
            continue
        items.append(_work_item(record))
    for record in _outcome_query(project_ids, allowed_team_ids, worker=subject):
        labels = _worker_labels("outcome", record)
        if subject and not _matches_worker(subject, labels, record["task"]):
            continue
        if cutoff and not _on_or_after(record["observed_at"], cutoff):
            continue
        items.append(_outcome_item(record))
    items.sort(key=_sort_key, reverse=True)
    window = items[offset : offset + limit]
    return {
        **page,
        "count": len(window),
        "total": len(items),
        "has_more": offset + len(window) < len(items),
        "workers": _worker_counts(items),
        "items": window,
    }


def _on_or_after(value: Any, cutoff: datetime) -> bool:
    stamp = _utc(value)
    return stamp is not None and stamp >= cutoff


def work_activity_grounding(
    query: str,
    project_ids: list[str],
    *,
    allowed_team_ids: list[str] | None = None,
) -> tuple[dict[str, Any], list[GraphEvidence]] | None:
    """Ground an activity question in Memory Work and reported outcomes, or None."""
    subjects = activity_subjects(query)
    if not subjects or not project_ids:
        return None
    items = _work_items(project_ids, subjects, allowed_team_ids)
    outcomes = _outcomes(project_ids, subjects, allowed_team_ids)
    if not items and not outcomes:
        return None

    evidence: list[GraphEvidence] = []
    lines: list[str] = []
    if items:
        lines.append("Assigned work (newest first):")
        for item in items:
            worker = f", worker {item['worker']}" if item["worker"] else ""
            text = (
                f"Memory Work {item['id']} ({item['status']}{worker}, "
                f"updated {item['updated_at'][:10]}): {_clip(item['objective'])}"
            )
            if item["last_event"]:
                text += f" Latest: {_clip(item['last_event'])}"
            lines.append(f"- {text}")
            evidence.append(
                GraphEvidence(
                    chunk_id=f"memory-work:{item['id']}",
                    text=text,
                    source_type="memory_work",
                    source_title=f"Memory Work {item['id']}",
                    source_url="",
                    metadata={
                        "source_id": f"memory_work:{item['id']}",
                        "project_id": item["project_id"],
                        "primary_lane": "work_ledger",
                        "retrieval_confidence": 0.9,
                    },
                    score=90.0,
                )
            )
    if outcomes:
        lines.append("Reported outcomes (newest first):")
        for outcome in outcomes:
            target = f" → {outcome['target']}" if outcome.get("target") else ""
            text = (
                f"{outcome['observed_at'][:10]} {outcome['outcome']}: "
                f"{_clip(outcome.get('action_type') or outcome['task'])}{target}. "
                f"{_clip(outcome['reason'])}"
            ).strip()
            lines.append(f"- {text}")
            evidence.append(
                GraphEvidence(
                    chunk_id=f"outcome:{outcome['id']}",
                    text=f"Task: {_clip(outcome['task'])}\n{text}",
                    source_type="work_outcome",
                    # Each outcome needs its own title: citations without a URL are
                    # grouped by title, which folded four outcomes into one.
                    source_title=(
                        f"Outcome {outcome['observed_at'][:10]}: "
                        f"{_clip(outcome.get('action_type') or outcome['task'])[:80]}"
                    ),
                    source_url=(
                        outcome["target"]
                        if str(outcome.get("target") or "").startswith("https://")
                        else ""
                    ),
                    metadata={
                        "source_id": f"outcome:{outcome['id']}",
                        "project_id": outcome["project_id"],
                        "primary_lane": "work_ledger",
                        "retrieval_confidence": 0.9,
                        "detail": json.dumps({"task": _clip(outcome["task"])}),
                    },
                    score=88.0,
                )
            )
    grounded = {
        "answer": "\n".join(lines),
        "likely_cause": "Not applicable — this lists recorded work, not a diagnosis.",
        "safe_actions": [],
        "approval_required": [],
        "sufficient": True,
        "supporting_chunk_ids": [item.chunk_id for item in evidence],
        "answer_kind": "work_activity",
    }
    return grounded, evidence
