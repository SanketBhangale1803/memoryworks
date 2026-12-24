"""Say so when an answer was written from only part of the matching evidence.

The context compiler keeps the evidence inside a token budget, so a broad
question can match more passages than the model is shown. A partial answer that
reads as a complete one is worse than a short one: the model is told what it is
not seeing, and the reader is told when the question asked for everything.

The counts come from the compiled context. A context without them (an older
stored one, or a lane that never compiled) is treated as complete.
"""

from __future__ import annotations

import re
from typing import Any

# Asks for every matching item, or for an overview of all of them. "at all" and
# "after all" are idioms, and "list" counts only as the verb opening the request:
# "why does the list page fail" asks for one cause, not for a full set.
_EXHAUSTIVE_RE = re.compile(
    r"^\W*(?:please\s+|(?:can|could|would)\s+you\s+(?:please\s+)?)?"
    r"(?:list|enumerate|summari[sz]e)\b"
    r"|(?<!\bat )(?<!\bafter )\ball\b"
    r"|\bevery\b|\beverything\b|\bhow many\b"
    r"|\b(?:complete|full|entire)\s+(?:list|history|set|summary|overview)\b",
    re.I,
)


def asks_for_everything(query: str) -> bool:
    return bool(_EXHAUSTIVE_RE.search(" ".join(query.split())))


def _count(compiled: dict[str, Any] | None, key: str) -> int:
    try:
        return max(0, int((compiled or {}).get(key) or 0))
    except (TypeError, ValueError):
        return 0


def context_coverage(compiled: dict[str, Any] | None) -> dict[str, Any]:
    """How much of the matching evidence the answer was written from."""
    omitted = _count(compiled, "omitted_relevant_count")
    truncated = _count(compiled, "truncated_count")
    return {
        "complete": not omitted and not truncated,
        "passages_read": len((compiled or {}).get("selected_evidence_ids") or []),
        "relevant_passages_omitted": omitted,
        "passages_shortened": truncated,
    }


def coverage_prompt(compiled: dict[str, Any] | None) -> str:
    """The line that tells the model its evidence is partial; empty when it is not."""
    coverage = context_coverage(compiled)
    if coverage["complete"]:
        return ""
    gaps = []
    if omitted := coverage["relevant_passages_omitted"]:
        gaps.append(f"{omitted} more matching passage(s) did not fit")
    if shortened := coverage["passages_shortened"]:
        gaps.append(f"{shortened} passage(s) below are excerpts")
    return (
        f"Coverage: the evidence is partial: {' and '.join(gaps)}. Never present a list, "
        "count or summary drawn from it as complete, and never conclude that something does "
        "not exist only because it is missing here.\n"
    )


def coverage_note(query: str, compiled: dict[str, Any] | None) -> str:
    """What the reader is told when a question asked for everything and got a part."""
    coverage = context_coverage(compiled)
    omitted = coverage["relevant_passages_omitted"]
    if not omitted or not asks_for_everything(query):
        return ""
    more = "1 more matching passage" if omitted == 1 else f"{omitted} more matching passages"
    return (
        f"This may be incomplete: {more} did not fit into this answer. "
        "Ask about a narrower topic or time period to cover the rest."
    )
