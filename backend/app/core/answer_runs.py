"""Ask answers that finish even when nobody is watching.

Closing or leaving the page used to stop an answer: the dropped connection was
treated like Stop. Now only Stop stops it. Each answer is recorded here as it
runs: its steps, then its result or error. A page that comes back reads it with
``GET /api/ask/stream/{id}``. Finished answers are kept for ``KEEP_DAYS``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.database import connect, row, utcnow

KEEP_DAYS = 7
# Steps arrive every few seconds while an answer runs. One that has not moved
# for this long belonged to an API process that stopped (a deploy or a crash).
LOST_AFTER = timedelta(minutes=10)
MAX_STEPS = 60


def start(answer_id: str, owner_id: str, workspace_id: str, question: str) -> None:
    now = utcnow()
    cutoff = (datetime.now(UTC) - timedelta(days=KEEP_DAYS)).isoformat()
    with connect() as conn:
        conn.execute("DELETE FROM answer_runs WHERE created_at < ?", (cutoff,))
        conn.execute(
            "INSERT INTO answer_runs (id,owner_id,workspace_id,question,status,created_at,updated_at) "
            "VALUES (?,?,?,?, 'running', ?, ?)",
            (answer_id, owner_id, workspace_id, question[:500], now, now),
        )


def add_step(answer_id: str, step: dict[str, Any]) -> None:
    with connect() as conn:
        found = conn.execute(
            "SELECT steps_json FROM answer_runs WHERE id=?", (answer_id,)
        ).fetchone()
        if not found:
            return
        steps = json.loads(found[0] or "[]")
        steps.append(
            {"label": str(step.get("label") or ""), "detail": str(step.get("detail") or "")}
        )
        conn.execute(
            "UPDATE answer_runs SET steps_json=?, updated_at=? WHERE id=?",
            (json.dumps(steps[-MAX_STEPS:]), utcnow(), answer_id),
        )


def finish(answer_id: str, status: str, *, result: Any = None, error: str = "") -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE answer_runs SET status=?, result_json=?, error=?, updated_at=? WHERE id=?",
            (
                status,
                json.dumps(result, default=str) if result is not None else None,
                error,
                utcnow(),
                answer_id,
            ),
        )


def get(answer_id: str, owner_id: str) -> dict[str, Any] | None:
    """The answer as its owner may see it, or None (unknown, expired, or someone else's)."""
    found = row("SELECT * FROM answer_runs WHERE id=? AND owner_id=?", (answer_id, owner_id))
    if not found:
        return None
    status = found["status"]
    error = found["error"]
    if status == "running":
        updated = datetime.fromisoformat(found["updated_at"])
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=UTC)
        if datetime.now(UTC) - updated > LOST_AFTER:
            status = "lost"
            error = "MemoryWorks restarted before this answer finished. Ask again."
    return {
        "id": found["id"],
        "status": status,
        "question": found["question"],
        "steps": json.loads(found["steps_json"] or "[]"),
        "answer": json.loads(found["result_json"]) if found["result_json"] else None,
        "error": error,
        "created_at": found["created_at"],
        "updated_at": found["updated_at"],
    }
