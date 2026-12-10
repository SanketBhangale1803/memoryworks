"""Answer "what has DeepSeek been working on?" from the work ledger.

A worker's activity is not in any document. It is in Memory Work items
(objective tagged ``[DeepSeek]`` or ``worker='DeepSeek'``) and in the outcomes
workers report after a briefing (``record_orgmemory_outcome``). This lane reads
those records directly, so the answer lists real tasks with their status
instead of guessing from files that only mention the name.
"""

from __future__ import annotations

import json
import re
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


def _work_items(
    project_ids: list[str], subjects: list[str], allowed_team_ids: list[str] | None
) -> list[dict[str, Any]]:
    scopes = ScopeService()
    project_sql, project_params = scopes.ids_sql("w.project_id", set(project_ids))
    visible_sql, visible_params = scopes.work_visibility_sql(allowed_team_ids, set(project_ids))
    records = rows(
        f"SELECT w.id,w.project_id,w.objective,w.status,w.worker,w.created_at,w.updated_at "
        f"FROM memory_work w WHERE {project_sql} AND {visible_sql} "
        "ORDER BY w.updated_at DESC LIMIT 200",
        (*project_params, *visible_params),
    )
    found = []
    for record in records:
        if any(
            _names(subject, record["worker"]) or _tagged(subject, record["objective"])
            for subject in subjects
        ):
            last = rows(
                "SELECT summary FROM memory_work_events WHERE work_id=? "
                "ORDER BY created_at DESC LIMIT 1",
                (record["id"],),
            )
            found.append({**record, "last_event": last[0]["summary"] if last else ""})
        if len(found) >= ITEM_LIMIT:
            break
    return found


def _outcomes(project_ids: list[str], subjects: list[str]) -> list[dict[str, Any]]:
    marks = ",".join("?" for _ in project_ids)
    records = rows(
        "SELECT o.id,o.outcome,o.reason,o.observed_at,a.action_type,a.target,a.actor,"
        "c.query AS task,c.project_id FROM outcome_events o "
        "JOIN context_events c ON c.id=o.context_event_id "
        "LEFT JOIN action_events a ON a.id=o.action_event_id "
        f"WHERE c.project_id IN ({marks}) ORDER BY o.observed_at DESC LIMIT 300",
        tuple(project_ids),
    )
    found = []
    for record in records:
        if any(
            _tagged(subject, record["task"]) or _names(subject, record["actor"] or "")
            for subject in subjects
        ):
            found.append(record)
        if len(found) >= OUTCOME_LIMIT:
            break
    return found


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
    outcomes = _outcomes(project_ids, subjects)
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
