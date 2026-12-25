"""Shorten a passage to the part that answers the question.

A passage that does not fit its share of the context budget used to keep only
its opening, which drops the answer whenever it sits further down. The excerpt
starts from the lines or sentences that carry the question's rarest terms and
grows outward from them until the limit is reached.
"""

from __future__ import annotations

import re
from collections import Counter

from app.graph.activation import bounded_query
from app.retrieval.memory_search import query_terms, tokens

GAP = "\n…\n"
# Matches in different places are kept apart, but only a few: every one needs
# surrounding text to be readable, and that text shares the same limit.
MAX_SEEDS = 3
MAX_UNIT_CHARS = 240

_BREAK_RE = re.compile(r"\n+|(?<=[.!?])\s+")

# Words that shape a request without naming its subject.
_REQUEST_TERMS = tokens(
    "list show give tell find summarize summarise summary enumerate explain describe "
    "every everything many full complete entire"
)


def distinctive_terms(query: str) -> set[str]:
    """The stemmed terms that say what the question is about, at most 16 or so."""
    return set(query_terms(bounded_query(query))) - _REQUEST_TERMS


def matches_question(text: str, terms: set[str]) -> bool:
    """True when the text carries at least half of the question's terms."""
    return bool(terms) and 2 * len(terms & tokens(text)) >= len(terms)


def excerpt(text: str, limit: int, terms: set[str]) -> str:
    """At most ``limit`` characters of ``text``, verbatim, with "…" where text was cut."""
    if len(text) <= limit:
        return text
    room = limit - 2 * len(GAP)
    if room <= 0:
        return text.lstrip()[: max(0, limit)].rstrip()

    units = _units(text, min(MAX_UNIT_CHARS, room))
    chosen: set[int] = set()
    used = 0
    runs = 0

    def add(index: int) -> bool:
        nonlocal used, runs
        start, end = units[index]
        joined = (index - 1 in chosen) + (index + 1 in chosen)
        # Every run of kept text costs one gap, plus one for the last cut.
        if used + end - start + len(GAP) * (runs + 2 - joined) > limit:
            return False
        chosen.add(index)
        used += end - start
        runs += 1 - joined
        return True

    # Grow every match by one unit at a time, so each gets context on both sides.
    edges = [(seed, step) for seed in _seeds(text, units, terms) if add(seed) for step in (1, -1)]
    while edges:
        grown = []
        for index, step in edges:
            index += step
            while index in chosen:
                index += step
            if 0 <= index < len(units) and add(index):
                grown.append((index, step))
        edges = grown

    pieces: list[list[int]] = []
    for index in sorted(chosen):
        start, end = units[index]
        if pieces and pieces[-1][1] == start:
            pieces[-1][1] = end
        else:
            pieces.append([start, end])
    kept = GAP.join(text[start:end].strip("\n").rstrip() for start, end in pieces)
    before = GAP.lstrip("\n") if pieces[0][0] > 0 else ""
    after = GAP.rstrip("\n") if pieces[-1][1] < len(text) else ""
    return f"{before}{kept}{after}"


def _seeds(text: str, units: list[tuple[int, int]], terms: set[str]) -> list[int]:
    """The units to build around: each adds terms the earlier ones did not cover."""
    found = [terms & tokens(text[start:end]) for start, end in units]
    frequency = Counter(term for matched in found for term in matched)
    seeds: list[int] = []
    covered: set[str] = set()
    while len(seeds) < MAX_SEEDS:
        gains = [sum(1 / frequency[term] for term in matched - covered) for matched in found]
        best = max(range(len(units)), key=gains.__getitem__)
        if not gains[best]:
            break
        seeds.append(best)
        covered |= found[best]
    return seeds or [0]


def _units(text: str, longest: int) -> list[tuple[int, int]]:
    """Spans of lines and sentences that cover the whole text, none over ``longest``."""
    units: list[tuple[int, int]] = []
    start = 0
    for stop in [*(match.end() for match in _BREAK_RE.finditer(text)), len(text)]:
        while stop - start > longest:
            space = text.rfind(" ", start + 1, start + longest)
            cut = space + 1 if space > start else start + longest
            units.append((start, cut))
            start = cut
        if stop > start:
            units.append((start, stop))
            start = stop
    return units
