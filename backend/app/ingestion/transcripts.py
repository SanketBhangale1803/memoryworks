"""Dated, line-addressable dialogue: one session date, then one turn per line.

Two ways in. A caller that already knows the structure passes transcript
metadata (``date_time`` plus ordered ``dia_ids``). Everyone else just uploads
text: a pasted meeting transcript, a chat export, interview notes in a Google
Doc. Those are recognised from the text itself, so a real upload gets the same
turn-aware indexing as a benchmark harness does.
"""

from __future__ import annotations

import re

from .extractors import DocumentChunk, _token_count, chunk_document
from .relative_dates import ground_dates, session_date

# "Melanie: ...", "Dr. Ana Ruiz: ...": up to three capitalised words.
TURN_RE = re.compile(r"^([A-Z][\w.'-]*(?:\s+[A-Z][\w.'-]*){0,2}):\s+(\S.*)$")
_DATE_IN_LINE = re.compile(
    r"(\d{4}-\d{2}-\d{2}"
    r"|\d{1,2}(?:st|nd|rd|th)?\s+[A-Z][a-z]{2,8},?\s+\d{4}"
    r"|[A-Z][a-z]{2,8}\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4})"
)
# Labels that open lines in changelogs, notes and docs. They recur like speakers
# ("Added: ...", "Fixed: ...") but nobody is talking.
LABELS = frozenset(
    """added changed fixed removed deprecated security breaking note notes warning tip
    important caution example status owner name type description summary step todo done
    action actions decision decisions problem solution input output error reason result
    goal goals risk risks update updates context background agenda attendees date time
    location priority severity impact cause fix version release""".split()
)
# A document is a transcript only when turns dominate it. Prose with the odd
# "Note: ..." line, or a config file of "Key: Value" pairs, stays a document.
TURN_SHARE = 0.7
MIN_TURNS = 4
CHUNK_TOKENS = 480


def source_chunks(content: str, transcript: dict | None = None) -> list[DocumentChunk]:
    """Turn-aware chunks for dialogue, document chunks for everything else.

    Parse only the source text, so indexing cannot reintroduce redacted utterances
    from a second copy in metadata. Fall back to documents on ambiguous input.
    """
    if isinstance(transcript, dict):
        return _explicit(content, transcript) or chunk_document(content)
    sessions = detect_sessions(content)
    if not sessions:
        return chunk_document(content)
    chunks: list[DocumentChunk] = []
    for stamp, turns in sessions:
        chunks.extend(_chunk_turns(stamp, turns, [f"L{number}" for *_, number in turns]))
    return chunks


def _explicit(content: str, transcript: dict) -> list[DocumentChunk]:
    lines = content.splitlines()
    ids = transcript.get("dia_ids")
    stamp = transcript.get("date_time")
    if not (
        stamp
        and lines
        and lines[0] == stamp
        and isinstance(ids, list)
        and len(ids) == len(lines) - 1
    ):
        return []
    turns = []
    for number, line in enumerate(lines[1:], start=2):
        speaker, split, message = line.partition(":")
        if not split or not speaker.strip():
            return []
        turns.append((speaker.strip(), message.strip(), number))
    return _chunk_turns(stamp, turns, ids)


def _session_stamp(line: str) -> str:
    """The line itself when it is a session heading carrying a date, else ''."""
    value = line.strip().strip("#*_ ").strip()
    if not value or len(value) > 80 or TURN_RE.match(value):
        return ""
    if session_date(value):
        return value
    match = _DATE_IN_LINE.search(value)
    return value if match and session_date(match.group(1).replace(",", "")) else ""


def stamp_date(stamp: str):
    """The calendar date of a session heading."""
    found = session_date(stamp)
    if found:
        return found
    match = _DATE_IN_LINE.search(stamp)
    return session_date(match.group(1).replace(",", "")) if match else None


def detect_sessions(content: str) -> list[tuple[str, list[tuple[str, str, int]]]]:
    """``[(session heading, [(speaker, message, line number), ...]), ...]`` or ``[]``."""
    sessions: list[tuple[str, list[tuple[str, str, int]]]] = []
    turns = other = 0
    for number, raw in enumerate(content.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        turn = TURN_RE.match(line)
        if turn and turn.group(1).casefold() in LABELS:
            turn = None
        if turn and sessions:
            sessions[-1][1].append((turn.group(1), turn.group(2).strip(), number))
            turns += 1
            continue
        stamp = _session_stamp(line)
        if stamp:
            sessions.append((stamp, []))
            continue
        other += 1
    sessions = [session for session in sessions if session[1]]
    spoken: dict[str, int] = {}
    for _, session_turns in sessions:
        for speaker, *_ in session_turns:
            spoken[speaker] = spoken.get(speaker, 0) + 1
    # People speak more than once. Config keys and labels mostly do not.
    recurring = [speaker for speaker, count in spoken.items() if count >= 2]
    if turns < MIN_TURNS or len(recurring) < 2 or turns < TURN_SHARE * (turns + other):
        return []
    return sessions


def _chunk_turns(
    stamp: str, raw_turns: list[tuple[str, str, int]], ids: list
) -> list[DocumentChunk]:
    session = stamp_date(stamp)
    turns = [
        (speaker, ground_dates(message, session), number) for speaker, message, number in raw_turns
    ]
    chunks: list[DocumentChunk] = []
    costs = [_token_count(f"{speaker}: {message}") + 1 for speaker, message, _ in turns]
    header = _token_count(stamp)
    covered = 0
    while covered < len(turns):
        # Keep the preceding exchange for references across a chunk boundary.
        # Reserve the first unread turn so even oversized messages make progress.
        start = covered
        size = header + costs[covered]
        end = covered + 1
        if (
            end < len(turns)
            and turns[covered][1].endswith("?")
            and size + costs[end] <= CHUNK_TOKENS
        ):
            size += costs[end]
            end += 1
        while start > max(0, covered - 2) and size + costs[start - 1] <= CHUNK_TOKENS:
            start -= 1
            size += costs[start]
        while end < len(turns) and size + costs[end] <= CHUNK_TOKENS:
            size += costs[end]
            end += 1
        # Keep a question with its reply when the boundary falls between them.
        if end < len(turns) and end - covered > 1 and turns[end - 1][1].endswith("?"):
            end -= 1
        # In an exchange a reply often depends on a much earlier turn.
        # Anchor the final window at the session end. Reuse spare capacity
        # without changing the number of chunks, the cap or the session.
        if end == len(turns) and start and any(name != turns[0][0] for name, _, _ in turns):
            while start and size + costs[start - 1] <= CHUNK_TOKENS:
                start -= 1
                size += costs[start]
        group = turns[start:end]
        speakers = list(dict.fromkeys(speaker for speaker, _, _ in group))
        text = "\n".join([stamp, *(f"{speaker}: {message}" for speaker, message, _ in group)])
        chunks.append(
            DocumentChunk(
                text=text,
                line_start=group[0][2],
                line_end=group[-1][2],
                section=f"{stamp} · {', '.join(speakers)}",
                token_count=_token_count(text),
                metadata={
                    "dia_ids": list(ids[start:end]),
                    "speakers": speakers,
                    "session_date_time": stamp,
                },
            )
        )
        covered = end
    return chunks
