"""OSM opening_hours parsing and the "open for the next N minutes" check (no database)."""

from datetime import datetime

import pytest

from apps.places.opening_hours import open_until, parse

# 2026-12-14 is a Monday.
MON, TUE, SAT, SUN = 14, 15, 19, 20


def at(day: int, hhmm: str) -> datetime:
    hours, minutes = map(int, hhmm.split(":"))
    return datetime(2026, 12, day, hours, minutes)


def closes(raw: str, start: datetime, stay: int = 30):
    timeline = parse(raw)
    assert timeline is not None, raw
    return open_until(timeline, start, stay)


def test_simple_range_open_and_closed():
    assert closes("Mo-Su 10:00-19:00", at(MON, "12:00")) == at(MON, "19:00")
    assert closes("Mo-Su 10:00-19:00", at(MON, "09:59")) is None


def test_stay_must_fit_before_closing():
    assert closes("Mo-Su 10:00-19:00", at(MON, "18:30")) == at(MON, "19:00")
    assert closes("Mo-Su 10:00-19:00", at(MON, "18:31")) is None


def test_weekday_selectors():
    raw = "Mo-Fr 09:00-17:00"
    assert closes(raw, at(TUE, "10:00")) == at(TUE, "17:00")
    assert closes(raw, at(SAT, "10:00")) is None
    assert closes("Mo,We,Fr 09:00-17:00", at(TUE, "10:00")) is None
    assert closes("Sa-Mo 09:00-17:00", at(MON, "10:00")) is not None  # wraps past Sunday


def test_rule_without_weekdays_means_every_day():
    assert closes("10:00-22:00", at(SUN, "21:00")) == at(SUN, "22:00")


def test_split_hours():
    raw = "Mo-Fr 09:00-12:00,13:30-18:30"
    assert closes(raw, at(MON, "11:00")) == at(MON, "12:00")
    assert closes(raw, at(MON, "12:15")) is None
    assert closes(raw, at(MON, "14:00")) == at(MON, "18:30")


def test_past_midnight_including_sunday_into_monday():
    assert closes("Mo-Su 18:00-02:00", at(TUE, "01:00")) == at(TUE, "02:00")
    assert closes("Su 20:00-03:00", at(MON, "01:00")) == at(MON, "03:00")


def test_always_open():
    assert closes("24/7", at(SUN, "23:50")) is not None  # the stay crosses into the next week
    assert closes("Mo-Su 00:00-24:00", at(SUN, "23:50")) is not None


def test_later_rule_replaces_earlier_for_its_days():
    raw = "Mo-Su 10:00-20:00; Su off"
    assert closes(raw, at(SAT, "12:00")) == at(SAT, "20:00")
    assert closes(raw, at(SUN, "12:00")) is None
    assert closes("Mo-Su 09:00-21:00; Sa 10:00-14:00", at(SAT, "16:00")) is None


def test_additional_rule_after_comma_adds():
    raw = "Mo-Su 09:00-13:00, Mo-Fr 15:00-19:00"
    assert closes(raw, at(MON, "10:00")) == at(MON, "13:00")
    assert closes(raw, at(MON, "16:00")) == at(MON, "19:00")
    assert closes(raw, at(SAT, "16:00")) is None
    assert closes("Mo-Fr 09:00-17:00, Sa 10:00-14:00", at(SAT, "11:00")) == at(SAT, "14:00")


def test_holiday_rules_are_ignored():
    raw = "Mo-Fr 09:00-12:00,13:30-18:30; Sa 09:00-17:00; PH closed"
    assert closes(raw, at(SAT, "10:00")) == at(SAT, "17:00")
    assert closes("Mo-Fr,PH 09:00-17:00", at(MON, "10:00")) == at(MON, "17:00")


def test_spacing_is_tolerated():
    assert closes("Mo - Sa 10:00 - 20:00", at(MON, "12:00")) == at(MON, "20:00")


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "sunrise-sunset",
        "09:00",
        "Mo-Sa",
        "8:00 AM - 6:00 PM",
        "Mar-Oct 08:00-11:30",
        "PH,Mo-Su 10:00-18:00+",
        "Mo-Fr 10:00-16:00; Sa[1,3,5] 10:00-13:00",
        "24:00-02:00",
    ],
)
def test_unsupported_strings_are_unknown_not_guessed(raw):
    assert parse(raw) is None
