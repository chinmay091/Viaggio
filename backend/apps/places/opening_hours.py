"""
OpenStreetMap ``opening_hours`` strings: parse the common subset, answer "is it open?".

Supported (https://wiki.openstreetmap.org/wiki/Key:opening_hours):

- ``24/7``
- weekday selectors: ``Mo``, ``Mo-Fr``, ``Mo,We,Fr``, ``Sa-Mo`` (wraps), or none (every day)
- time ranges: ``09:00-18:00``, ``09:00-13:00,14:00-18:00``, ``18:00-02:00`` (past midnight)
- ``off`` / ``closed``
- ``;`` between rules: a later rule replaces earlier ones for the days it names
- ``,`` between rules (``Mo-Fr 09:00-17:00, Sa 10:00-14:00``): adds to those days
- ``PH`` / ``SH`` (public and school holidays): ignored, since holidays are not known here

Anything else (months, dates, ``sunrise``, ``+``, comments, ``||``) makes :func:`parse`
return ``None``: the hours are treated as unknown rather than guessed.
"""

import re
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Optional

DAYS = ("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")
WEEK = 7 * 24 * 60

_DAY = r"(?:Mo|Tu|We|Th|Fr|Sa|Su|PH|SH)"
_DAY_RANGE = rf"{_DAY}(?:-{_DAY})?"
_TIME = r"(?:[01]?\d|2[0-4]):[0-5]\d"
_RULE = re.compile(
    rf"^(?P<days>{_DAY_RANGE}(?:,{_DAY_RANGE})*)?"
    rf"\s*(?P<times>{_TIME}-{_TIME}(?:,{_TIME}-{_TIME})*)?"
    r"\s*(?P<off>off|closed)?$"
)
# A comma after a time and before a weekday starts an additional rule.
_ADDITIONAL_RULE = re.compile(rf"(?<=\d)\s*,\s*(?={_DAY}\b)")

#: Merged open intervals, in minutes from Monday 00:00 of the current week. They span
#: the week before and after too, so a stay that crosses midnight on Sunday is answered.
Timeline = tuple[tuple[int, int], ...]


def _minutes(hhmm: str) -> int:
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def _days(selector: Optional[str]) -> Optional[list[int]]:
    """Weekday indexes for a selector; None when it names only holidays."""
    if not selector:
        return list(range(7))
    days: list[int] = []
    named_a_weekday = False
    for part in selector.split(","):
        first, _, last = part.partition("-")
        if first in ("PH", "SH") or last in ("PH", "SH"):
            continue
        named_a_weekday = True
        start = DAYS.index(first)
        end = DAYS.index(last) if last else start
        span = (end - start) % 7
        days.extend((start + i) % 7 for i in range(span + 1))
    return days if named_a_weekday else None


def _intervals(times: str) -> Optional[list[tuple[int, int]]]:
    result = []
    for part in times.split(","):
        start_s, end_s = part.split("-")
        start, end = _minutes(start_s), _minutes(end_s)
        if start >= 24 * 60:
            return None
        if end <= start:
            end += 24 * 60  # closes after midnight
        result.append((start, end))
    return result


def _normalize(raw: str) -> str:
    text = " ".join(raw.split())
    text = re.sub(r"\s*-\s*", "-", text)
    return re.sub(r"\s*,\s*", ",", text)


@lru_cache(maxsize=8192)
def parse(raw: str) -> Optional[Timeline]:
    """The open intervals for an ``opening_hours`` string, or None if it is not understood."""
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    week: list[list[tuple[int, int]]] = [[] for _ in range(7)]
    if text == "24/7":
        week = [[(0, 24 * 60)] for _ in range(7)]
    else:
        for rule_group in text.split(";"):
            for position, rule in enumerate(_ADDITIONAL_RULE.split(rule_group.strip())):
                rule = rule.strip()
                if not rule:
                    continue
                if rule == "24/7":
                    days, intervals = list(range(7)), [(0, 24 * 60)]
                else:
                    match = _RULE.match(_normalize(rule))
                    if match is None or not (match["times"] or match["off"]):
                        return None
                    days = _days(match["days"])
                    if days is None:
                        continue  # a holiday-only rule
                    intervals = [] if match["off"] else _intervals(match["times"])
                    if intervals is None:
                        return None
                for day in days:
                    if position == 0 or not intervals:
                        week[day] = list(intervals)  # ";" rule, or "off": replaces
                    else:
                        week[day].extend(intervals)  # "," rule: adds

    spans = sorted(
        (offset + day * 24 * 60 + start, offset + day * 24 * 60 + end)
        for offset in (-WEEK, 0, WEEK)
        for day in range(7)
        for start, end in week[day]
    )
    merged: list[list[int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return tuple((start, end) for start, end in merged)


def open_until(timeline: Timeline, start: datetime, stay_minutes: int) -> Optional[datetime]:
    """
    When the place closes, if it is open from ``start`` (local time) for at least
    ``stay_minutes``; otherwise None. Open around the clock returns ``start`` + 7 days.
    """
    monday = (start - timedelta(days=start.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    at = int((start - monday).total_seconds() // 60)
    for open_start, open_end in timeline:
        if open_start <= at and at + stay_minutes <= open_end:
            return start + timedelta(minutes=min(open_end - at, WEEK))
    return None
