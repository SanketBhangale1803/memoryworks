"""Earlier attempts at similar work, and how they ended.

The ledger records what each agent did with a briefing. This module reads it
back, so the next agent hears "that was tried and rejected" before it starts
instead of after. Three rules keep that useful:

* **An attempt is a report, not a fact.** The text was written by whoever did
  the work. It is returned next to company memory, never mixed into it, and it
  never moves a verdict.
* **Only GitHub's own deliveries count as verification.** `signal` is free text
  on the outcomes API, so a report calling itself "ci" proves nothing. A
  delivery is recognised by its idempotency key, which that route cannot set.
* **Silence beats a weak match.** One shared word is a coincidence. An attempt
  has to share several distinctive terms with the task to be shown.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from datetime import UTC, datetime
from typing import Any

from app.core.database import rows
from app.governance.scopes import ScopeService
from app.retrieval.memory_search import STOPWORDS, stem

MAX_ATTEMPTS = 5
# One long job reports many milestones. Two are enough to tell its story and
# leave room for other jobs.
MAX_PER_BRIEFING = 2
SCAN_LIMIT = 500
MATCH_FLOOR = 0.3
MIN_SHARED_TERMS = 2
# A long brief states its goal first; its tail is process and file lists that
# every brief shares.
TASK_CHARS = 600
TASK_CLIP = 240
REASON_CLIP = 400

_DELIVERED_SIGNALS = ("ci", "github")
_PREFIX_RE = re.compile(r"^\s*(?:\[[^\]]{1,40}\]\s*)+")
_WORD_RE = re.compile(r"[a-z0-9]+")
# Ids such as work_57b1da45f63343af938a name a ticket, not a subject.
_ID_RE = re.compile(r"\b[a-z]{2,8}_[0-9a-f]{12,}\b")
# Words nearly every task contains, on top of the shared stopwords.
_COMMON = STOPWORDS | frozenset(
    "build create every fix implement improve main one per them two work".split()
)


def prior_attempts(
    workspace_id: str,
    project_id: str,
    task: str,
    *,
    allowed_team_ids: list[str] | None = None,
    limit: int = MAX_ATTEMPTS,
) -> list[dict[str, Any]]:
    """Reported attempts at work like this task in one project, best match first."""
    wanted = _terms(task[:TASK_CHARS])
    if not workspace_id or not project_id or len(wanted) < MIN_SHARED_TERMS:
        return []

    by_briefing: dict[str, list[dict[str, Any]]] = {}
    for record in _reported(workspace_id, project_id, allowed_team_ids):
        by_briefing.setdefault(record["briefing_id"], []).append(record)
    if not by_briefing:
        return []

    task_terms = {
        briefing_id: _terms(_subject(records[0]["task"])[:TASK_CHARS])
        for briefing_id, records in by_briefing.items()
    }
    # A term's weight is how rare it is across jobs, counted once per job so a
    # job with fifteen reports does not make its own subject look common.
    frequency: Counter[str] = Counter()
    for briefing_id, records in by_briefing.items():
        terms = set(task_terms[briefing_id])
        for record in records:
            terms |= _action_terms(record)
        frequency.update(terms)
    total = len(by_briefing)

    def weigh(terms: set[str]) -> float:
        return sum(math.log(1 + total / max(frequency[term], 1)) for term in terms)

    def similarity(terms: set[str]) -> float:
        shared = wanted & terms
        if len(shared) < MIN_SHARED_TERMS:
            return 0.0
        return weigh(shared) / math.sqrt(weigh(wanted) * weigh(terms))

    found: list[dict[str, Any]] = []
    for briefing_id, records in by_briefing.items():
        delivered = [record for record in records if _delivered(record)]
        verified = max(delivered, key=_observed)["outcome"] if delivered else ""
        # GitHub's deliveries judge the reported attempts. They stand as the
        # attempt only when nobody reported one.
        reported = [record for record in records if not _delivered(record)]
        candidates = reported or [max(delivered, key=_observed)]
        whole_task = similarity(task_terms[briefing_id])
        scored = [
            (max(whole_task, similarity(_action_terms(record))), record) for record in candidates
        ]
        scored = [item for item in scored if item[0] >= MATCH_FLOOR]
        scored.sort(key=lambda item: (item[0], _observed(item[1])), reverse=True)
        found.extend(_shape(record, score, verified) for score, record in scored[:MAX_PER_BRIEFING])
    found.sort(key=lambda item: (item["similarity"], _observed(item)), reverse=True)
    return found[: max(0, limit)]


def _reported(
    workspace_id: str, project_id: str, allowed_team_ids: list[str] | None
) -> list[dict[str, Any]]:
    """Outcomes of this project's briefings whose evidence the caller may see."""
    visible_sql, visible_params = ScopeService().context_visibility_sql(allowed_team_ids)
    return rows(
        "SELECT o.id AS attempt_id, o.context_event_id AS briefing_id, o.outcome, o.signal,"
        " o.reason, o.observed_at, o.idempotency_key, a.action_type, a.target,"
        " context_events.query AS task"
        " FROM outcome_events o"
        " JOIN context_events ON context_events.id=o.context_event_id"
        " LEFT JOIN action_events a ON a.id=o.action_event_id"
        " WHERE context_events.workspace_id=? AND context_events.project_id=?"
        " AND context_events.answer_scope='briefing' AND o.outcome!='unknown'"
        f" AND {visible_sql}"
        " ORDER BY o.observed_at DESC, o.id DESC LIMIT ?",
        (workspace_id, project_id, *visible_params, SCAN_LIMIT),
    )


def _shape(record: dict[str, Any], score: float, verified: str) -> dict[str, Any]:
    signal = str(record["signal"] or "agent")
    return {
        "attempt_id": record["attempt_id"],
        "briefing_id": record["briefing_id"],
        "task": _clip(_subject(record["task"]), TASK_CLIP),
        "action": str(record["action_type"] or ""),
        "outcome": record["outcome"],
        "reason": _clip(record["reason"], REASON_CLIP),
        "target": str(record["target"] or ""),
        "signal": "agent" if signal in _DELIVERED_SIGNALS and not _delivered(record) else signal,
        "verified_outcome": verified,
        "observed_at": record["observed_at"],
        "similarity": round(score, 3),
    }


def _delivered(record: dict[str, Any]) -> bool:
    return bool(record["idempotency_key"]) and record["signal"] in _DELIVERED_SIGNALS


def _observed(record: dict[str, Any]) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(record["observed_at"] or "").replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _subject(query: str) -> str:
    """The task without its "[briefing] [Worker]" labels."""
    return _PREFIX_RE.sub("", str(query or ""))


def _action_terms(record: dict[str, Any]) -> set[str]:
    return _terms(str(record["action_type"] or "").replace("_", " "))


def _terms(text: str) -> set[str]:
    text = _ID_RE.sub(" ", _subject(text).casefold())
    return {
        stem(word)
        for word in _WORD_RE.findall(text)
        if len(word) > 2 and word not in _COMMON and not word.isdigit()
    }


def _clip(text: Any, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
