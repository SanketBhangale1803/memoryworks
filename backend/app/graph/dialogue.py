"""A query-local graph of speakers and named mentions in activated dialogue."""

from __future__ import annotations

import calendar
import json
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass

from app.retrieval.dialogue import WHEN_QUESTION_RE

from .attributes import attribute_keys, attributes, requested_attributes

_WORDS = re.compile(r"[^\W\d_][\w'-]*", re.UNICODE)
_INFERENCE = {"would", "might", "likely", "probably"}
_SELF_REPORT = re.compile(
    r"\b(?:I (?:love|like|prefer|enjoy|want|plan|hope|hate|dislike|usually|often)"
    r"|I['’](?:m|ve)|my favou?rite"
    r"|I (?:am|have|own|work|live|grew up)|my (?:job|goal|dream|family))\b",
    re.I,
)
_CALENDAR = {name.casefold() for name in (*calendar.month_name, *calendar.day_name)}
# ground_dates appends a day, range, month or year in parentheses.
_DATE = r"(?:(?:\d{1,2} )?(?:" + "|".join(calendar.month_name[1:]) + r") )?\d{4}"
_GROUNDED = re.compile(rf"\({_DATE}(?: to {_DATE})?\)")
_STOP = frozenset(
    "the this there that these those where when which what who whom whose why how and for from"
    " are was were been has had have did does can could would should will about with his her she"
    " him they their them into some any like just really you your our yes but not also".split()
)


def _key(word: str) -> str:
    word = word.casefold().removesuffix("'s")
    for suffix in ("ing", "ed", "s"):
        if len(word) >= len(suffix) + 4 and word.endswith(suffix):
            return word.removesuffix(suffix)
    return word


@dataclass
class Turn:
    chunk: str
    session: tuple[str, str]
    speaker: str
    terms: set[str]
    mentions: set[str]
    facets: set[str]
    self_report: bool
    grounded: bool


def _turns(records: list[dict], requested: set[str], inference: bool, temporal: bool):
    for record in records:
        raw = record.get("metadata_json") or {}
        if isinstance(raw, str):
            if '"session_date_time"' not in raw:
                continue
            try:
                raw = json.loads(raw)
            except ValueError:
                continue
        if not isinstance(raw, dict) or not raw.get("dia_ids") or not raw.get("session_date_time"):
            continue
        for line in record["text"].splitlines()[1:]:
            name, sep, message = line.partition(": ")
            if not sep or not name:
                continue
            words = _WORDS.findall(message)
            terms = {_key(word) for word in words if len(word) > 2}
            mentions = {word.casefold() for word in words if word.istitle() and len(word) > 2}
            yield Turn(
                record["id"],
                (record["item_id"], str(raw["session_date_time"])),
                name.casefold(),
                terms,
                mentions - _STOP - _CALENDAR,
                attributes(words) & requested if requested else set(),
                inference and bool(_SELF_REPORT.search(message)),
                temporal and bool(_GROUNDED.search(message)),
            )


def dialogue_links(records: list[dict], query: str) -> tuple[dict[str, float], list[str]]:
    """Prefer evidence from the named speaker and propagate one hop via rare names."""
    words = {word.casefold().removesuffix("'s") for word in _WORDS.findall(query)}
    requested = requested_attributes(words)
    inference = bool(words & _INFERENCE)
    if inference:
        # For recommendations a related experience can support a judgement.
        # A factual question about a specific instance still needs that instance.
        requested.update(attributes(list(words)))
    turns = list(_turns(records, requested, inference, bool(WHEN_QUESTION_RE.match(query))))
    if not turns:
        return {}, []
    speakers = {turn.speaker for turn in turns}
    addressed = {name for name in speakers if re.search(rf"\b{re.escape(name)}\b", query, re.I)}
    # A personal preference cannot be attributed to a group.
    personal = inference and len(addressed) == 1
    topics = {_key(word) for word in words - _STOP - speakers if len(word) > 2}
    if personal:
        topics -= _INFERENCE
    if not topics and not personal:
        return {}, []
    counts = Counter(term for turn in turns for term in turn.terms & topics)
    weights = {term: math.log1p(len(turns) / count) for term, count in counts.items()}
    facet_count = sum(bool(turn.facets) for turn in turns)
    facet_weight = math.log1p(len(turns) / max(1, facet_count))
    frequency = Counter(name for turn in turns for name in turn.mentions)
    scores: dict[str, float] = defaultdict(float)
    links: dict[str, tuple[Turn, float]] = {}
    for turn in turns:
        matches = turn.terms & topics
        self_report = personal and turn.self_report and turn.speaker in addressed
        if not matches and not turn.facets:
            if self_report:
                # A weak fallback only. Never start another hop from it.
                scores[turn.chunk] = max(scores[turn.chunk], 1.0)
            continue
        score = sum(weights[term] for term in matches)
        if turn.facets:
            score = max(score, facet_weight)
        if turn.speaker in addressed:
            score *= 1.8
            if self_report:
                score *= 1.5
        # A date only supports the matching turn, never the entire chunk
        # or another session reached through a name in that turn.
        dated = turn.grounded and bool(matches) and (not addressed or turn.speaker in addressed)
        scores[turn.chunk] = max(scores[turn.chunk], score * 1.5 if dated else score)
        for name in sorted(turn.mentions - words):
            if name not in links or score > links[name][1]:
                links[name] = turn, score
    pivots = sorted(
        links,
        key=lambda name: (
            links[name][1] / math.sqrt(frequency[name]),
            # Among equally strong names, prefer a speaker who can supply
            # their own account in the second session.
            name in speakers,
        ),
        reverse=True,
    )[:3]
    for name in pivots:
        source, strength = links[name]
        for turn in turns:
            if turn.session != source.session and (name == turn.speaker or name in turn.mentions):
                scores[turn.chunk] = max(scores[turn.chunk], strength * 0.7)
    keys = [key for name in sorted(addressed) for key in attribute_keys(name, requested)]
    return dict(scores), (keys + pivots)[:3]
