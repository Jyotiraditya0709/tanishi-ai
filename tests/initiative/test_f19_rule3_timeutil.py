"""F19 rule 3: tanishi/initiative/timeutil.py, every branch of parse() and the two formatters."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

from tanishi.initiative.timeutil import compact, iso, parse


def test_parse_z_suffix_both_cases_is_utc() -> None:
    want = datetime(2027, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert parse("2027-01-02T03:04:05Z") == want
    assert parse("2027-01-02T03:04:05z") == want
    assert parse("  2027-01-02T03:04:05Z  ") == want
    assert parse("2027-01-02T03:04:05Z").utcoffset() == timedelta(0)


def test_parse_offset_is_converted_to_utc() -> None:
    got = parse("2027-01-02T03:04:05+05:30")
    assert got == datetime(2027, 1, 1, 21, 34, 5, tzinfo=UTC)
    assert got.tzinfo is UTC or got.utcoffset() == timedelta(0)
    assert got.hour == 21  # converted, not merely labelled


def test_parse_naive_text_is_read_as_utc() -> None:
    got = parse("2027-01-02T03:04:05")
    assert got == datetime(2027, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert got.hour == 3 and got.utcoffset() == timedelta(0)


def test_parse_datetime_objects() -> None:
    naive = datetime(2027, 1, 2, 3, 4, 5)  # noqa: DTZ001 (a naive value is the point)
    assert parse(naive) == naive.replace(tzinfo=UTC)
    assert parse(naive).tzinfo is not None
    plus5 = timezone(timedelta(hours=5))
    aware = datetime(2027, 1, 2, 3, 4, 5, tzinfo=plus5)
    got = parse(aware)
    assert got is aware  # an aware datetime is returned untouched
    assert got.utcoffset() == timedelta(hours=5)


def test_parse_rejects_what_is_not_a_time() -> None:
    for bad in (None, "", "   ", "not a time", "2027-13-45T00:00:00", "Z", 12345, 1.5, b"2027-01-01", [], {}):
        assert parse(bad) is None


def test_iso_and_compact_render_utc() -> None:
    plus2 = timezone(timedelta(hours=2))
    dt = datetime(2027, 1, 2, 5, 4, 5, 123456, tzinfo=plus2)
    assert iso(dt) == "2027-01-02T03:04:05.123456+00:00"
    assert iso(datetime(2027, 1, 2, 3, 4, 5, tzinfo=UTC)) == "2027-01-02T03:04:05.000000+00:00"
    assert compact(dt) == "20270102T030405Z"
    assert parse(iso(dt)) == dt
