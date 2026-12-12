"""Read conversations the way a person reads them.

Chat exports, meeting notes and Slack transcripts share one shape: a dated
session followed by ``Speaker: what they said`` turns. Three things matter when
answering from them and none of them is a keyword:

- who said a line (``Melanie: I ran a charity race``) is attribution, not content,
  and a name that is merely addressed (``Thanks, Melanie!``) answers nothing;
- relative time is relative to the session: "yesterday" in a conversation held
  on 8 May 2023 is 7 May 2023;
- a "when" question is answered with a date, not with the sentence alone.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

# "Melanie: ...", "Dr. Ana Ruiz: ...". Up to three capitalised words, then a
# sentence that starts the way spoken sentences do. Lowercase or snake_case keys
# ("timeout: 30", "color: red;") and labels with lowercase values ("Owner: the
# payments team") are fields, not people, and stay excluded.
SPEAKER_RE = re.compile(r"^([A-Z][\w.'-]*(?:\s+[A-Z][\w.'-]*){0,2}):\s+([A-Z0-9\"'“‘(\[].*)$")

_MONTHS = {
    name: index
    for index, names in enumerate(
        (
            ("january", "jan"),
            ("february", "feb"),
            ("march", "mar"),
            ("april", "apr"),
            ("may",),
            ("june", "jun"),
            ("july", "jul"),
            ("august", "aug"),
            ("september", "sep", "sept"),
            ("october", "oct"),
            ("november", "nov"),
            ("december", "dec"),
        ),
        start=1,
    )
    for name in names
}
_MONTH_NAMES = (
    "January February March April May June July August September October November December"
).split()
_WEEKDAYS = "monday tuesday wednesday thursday friday saturday sunday".split()
_MONTH = r"(january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)"
_DAY_MONTH_YEAR = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+{_MONTH},?\s+(\d{{4}})\b", re.I)
_MONTH_DAY_YEAR = re.compile(rf"\b{_MONTH}\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})\b", re.I)
_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")

WHEN_QUESTION_RE = re.compile(
    r"^\s*(?:@\w+\s+)?(?:when\b|what\s+(?:year|month|day|date|time)\b|how\s+long\s+ago\b)",
    re.I,
)
TEMPORAL_RE = re.compile(
    r"\b(?:yesterday|today|tonight|tomorrow|last|next|ago|this\s+(?:week|month|year|weekend)"
    r"|weekend|\d{4}|" + _MONTH + r")\b",
    re.I,
)


def speaker_turn(line: str) -> tuple[str, str] | None:
    """``(speaker, said)`` for a dialogue line, or None."""
    match = SPEAKER_RE.match(line.strip())
    if not match:
        return None
    said = match.group(2).strip()
    if len(said.split()) < 2:
        return None
    return match.group(1), said


def speakers(text: str) -> set[str]:
    """Every speaker named at the start of a turn in ``text``."""
    found: set[str] = set()
    for line in text.splitlines():
        turn = speaker_turn(line)
        if turn:
            found.add(turn[0])
    return found


def parse_date(text: str) -> date | None:
    """The first calendar date written in ``text``."""
    for pattern, order in ((_DAY_MONTH_YEAR, "dmy"), (_MONTH_DAY_YEAR, "mdy")):
        match = pattern.search(text)
        if match:
            if order == "dmy":
                day, month, year = match.group(1), match.group(2), match.group(3)
            else:
                month, day, year = match.group(1), match.group(2), match.group(3)
            try:
                return date(int(year), _MONTHS[month.casefold()], int(day))
            except (KeyError, ValueError):
                return None
    match = _ISO.search(text)
    if match:
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            return None
    return None


def session_date(text: str, line: str) -> date | None:
    """The date of the session ``line`` was said in: the last date line above it."""
    found: date | None = None
    for raw in text.splitlines():
        if raw.strip() == line.strip() or line.strip() in raw:
            break
        if not speaker_turn(raw):
            found = parse_date(raw) or found
    return found


def _day(value: date) -> str:
    return f"{value.day} {_MONTH_NAMES[value.month - 1]} {value.year}"


def _month(value: date) -> str:
    return f"{_MONTH_NAMES[value.month - 1]} {value.year}"


def _shift_month(value: date, months: int) -> date:
    index = value.year * 12 + value.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def resolve_relative_time(said: str, spoken_on: date) -> str:
    """The date or period a relative expression in ``said`` refers to, if any."""
    lowered = said.casefold()
    if re.search(r"\byesterday\b", lowered):
        return _day(spoken_on - timedelta(days=1))
    if re.search(r"\b(?:today|tonight|this morning|this afternoon)\b", lowered):
        return _day(spoken_on)
    if re.search(r"\btomorrow\b", lowered):
        return _day(spoken_on + timedelta(days=1))
    weekday = re.search(r"\blast\s+(" + "|".join(_WEEKDAYS) + r")\b", lowered)
    if weekday:
        return f"the {weekday.group(1).title()} before {_day(spoken_on)}"
    weekday = re.search(r"\bnext\s+(" + "|".join(_WEEKDAYS) + r")\b", lowered)
    if weekday:
        return f"the {weekday.group(1).title()} after {_day(spoken_on)}"
    if re.search(r"\blast\s+weekend\b", lowered):
        return f"the weekend before {_day(spoken_on)}"
    if re.search(r"\blast\s+week\b", lowered):
        return f"the week before {_day(spoken_on)}"
    if re.search(r"\bnext\s+week\b", lowered):
        return f"the week after {_day(spoken_on)}"
    if re.search(r"\blast\s+month\b", lowered):
        return _month(_shift_month(spoken_on, -1))
    if re.search(r"\bnext\s+month\b", lowered):
        return _month(_shift_month(spoken_on, 1))
    if re.search(r"\bthis\s+month\b", lowered):
        return _month(spoken_on)
    if re.search(r"\blast\s+year\b", lowered):
        return str(spoken_on.year - 1)
    if re.search(r"\bnext\s+year\b", lowered):
        return str(spoken_on.year + 1)
    if re.search(r"\bthis\s+year\b", lowered):
        return str(spoken_on.year)
    ago = re.search(r"\b(\d+|a|one|two|three|four|five)\s+(day|week|month|year)s?\s+ago\b", lowered)
    if ago:
        words = {"a": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
        count = int(words.get(ago.group(1), ago.group(1) if ago.group(1).isdigit() else 1))
        unit = ago.group(2)
        if unit == "day":
            return _day(spoken_on - timedelta(days=count))
        if unit == "week":
            return f"the week of {_day(spoken_on - timedelta(weeks=count))}"
        if unit == "month":
            return _month(_shift_month(spoken_on, -count))
        return str(spoken_on.year - count)
    return ""


def when_said(text: str, line: str) -> str:
    """When the event in ``line`` happened, as precisely as the session allows."""
    spoken_on = session_date(text, line)
    explicit = parse_date(line)
    if explicit:
        return _day(explicit)
    if not spoken_on:
        return ""
    return resolve_relative_time(line, spoken_on) or _day(spoken_on)
