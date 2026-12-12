"""Resolve relative times against a source's local calendar, never the worker clock."""

import re
from datetime import date, datetime, timedelta

_NUMBERS = "one two three four five six seven eight nine ten eleven twelve".split()
_WEEKDAYS = "monday tuesday wednesday thursday friday saturday sunday".split()
_RELATIVE = re.compile(
    r"\b(?:today|yesterday|tomorrow|tonight|the day before yesterday|the day after tomorrow"
    r"|(?:last|this|next) (?:weekend|week|month|year|night|"
    + "|".join(_WEEKDAYS)
    + r")(?! of\b)|(?:a|an|\d{1,3}|"
    + "|".join(_NUMBERS)
    + r") (?:day|weekend|week|month|year)s? ago)\b",
    re.I,
)


def session_date(stamp: str) -> date | None:
    try:
        return datetime.fromisoformat(stamp).date()
    except ValueError:
        pass
    day = stamp.rsplit(" on ", 1)[-1].replace(",", "")
    for fmt in ("%d %B %Y", "%B %d %Y", "%d %b %Y", "%b %d %Y"):
        try:
            return datetime.strptime(day, fmt).date()
        except ValueError:
            continue
    return None


def _day(value: date) -> str:
    return f"{value.day} {value:%B %Y}"


def _resolve(phrase: str, session: date) -> str:
    days = {
        "today": 0,
        "tonight": 0,
        "yesterday": -1,
        "tomorrow": 1,
        "the day before yesterday": -2,
        "the day after tomorrow": 2,
    }
    if phrase in days:
        return _day(session + timedelta(days=days[phrase]))
    prefix, unit, *ago = phrase.split()
    if ago:
        unit = unit.removesuffix("s")
        if prefix.isdigit():
            offset = -int(prefix)
        else:
            offset = -(_NUMBERS.index(prefix) + 1) if prefix in _NUMBERS else -1
    else:
        offset = {"last": -1, "this": 0, "next": 1}[prefix]
    if unit in {"night", "day"}:
        return _day(session + timedelta(days=offset))
    if unit == "year":
        return str(date(session.year + offset, 1, 1).year)
    if unit == "month":
        years, month = divmod(session.month - 1 + offset, 12)
        return date(session.year + years, month + 1, 1).strftime("%B %Y")
    if unit in _WEEKDAYS:
        distance = _WEEKDAYS.index(unit) - session.weekday()
        if offset < 0 and distance >= 0:
            distance -= 7
        if offset > 0 and distance <= 0:
            distance += 7
        return _day(session + timedelta(days=distance))
    if unit == "week" and ago:
        return _day(session + timedelta(weeks=offset))
    monday = session + timedelta(weeks=offset, days=-session.weekday())
    start = monday + timedelta(days=5) if unit == "weekend" else monday
    return f"{_day(start)} to {_day(monday + timedelta(days=6))}"


def ground_dates(text: str, session: date | None) -> str:
    if session is None:
        return text

    def annotate(match: re.Match) -> str:
        phrase = match.group()
        try:
            resolved = _resolve(phrase.lower(), session)
        except (OverflowError, ValueError):
            return phrase
        return f"{phrase} ({resolved})"

    return _RELATIVE.sub(annotate, text)
