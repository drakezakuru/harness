"""ORCH-09: расписания Wire (daily/interval/cron) и правила перевода часов."""

from datetime import UTC, datetime, timedelta

import pytest

from swarmdeck.services.schedule import (
    ScheduleError,
    latest_due,
    parse_cron,
    parse_schedule,
    upcoming,
)


def utc(*args):
    return datetime(*args, tzinfo=UTC)


def cron(expression, tz="UTC"):
    return parse_schedule({"kind": "cron", "timezone": tz, "expression": expression})


@pytest.mark.parametrize(
    "expression",
    ["* * * *", "* * * * * *", "@daily", "*/0 * * * *", "60 * * * *", "* 24 * * *", "* * 0 * *", "* * * 13 *", "* * * * 7",
     "* * * JAN *", "* * * * MON", "5-1 * * * *", "5/10 * * * *", "1,,2 * * * *", "٣ * * * *", "L * * * *", "?", "0 0 31 2 *", "0 0 30 2 *", "0 0 31 4,6 *"],
)
def test_invalid_cron_is_rejected(expression):
    with pytest.raises(ScheduleError):
        parse_cron(expression)


def test_a_day_that_exists_in_some_selected_month_is_accepted():
    parse_cron("0 0 29 2 *")  # в високосный год бывает
    parse_cron("0 0 31 4,5 *")
    parse_cron("0 0 31 2 1")  # при заданном дне недели действует «или»


def test_valid_cron_ranges_lists_and_steps():
    fields = parse_cron("0,30 8-18/5 1-10 */3 1-5")
    assert fields.minutes == {0, 30} and fields.hours == {8, 13, 18} and fields.days == set(range(1, 11))
    assert fields.months == {1, 4, 7, 10} and fields.weekdays == {1, 2, 3, 4, 5}


@pytest.mark.parametrize(
    "data",
    [
        {"kind": "daily", "timezone": "UTC", "local_time": "24:00"},
        {"kind": "daily", "timezone": "UTC", "local_time": "9:00"},
        {"kind": "daily", "timezone": "Mars/Base", "local_time": "09:00"},
        {"kind": "daily", "timezone": "../etc/passwd", "local_time": "09:00"},
        {"kind": "daily", "timezone": "UTC", "local_time": "09:00", "extra": 1},
        {"kind": "interval", "timezone": "UTC", "seconds": 3540, "anchor_at": "2026-01-01T00:00:00+00:00"},
        {"kind": "interval", "timezone": "UTC", "seconds": 3601, "anchor_at": "2026-01-01T00:00:00+00:00"},
        {"kind": "interval", "timezone": "UTC", "seconds": 1_000_000_000_020, "anchor_at": "2026-01-01T00:00:00+00:00"},
        {"kind": "interval", "timezone": "UTC", "seconds": 3600, "anchor_at": "2026-01-01T00:00:00"},
        {"kind": "interval", "timezone": "UTC", "seconds": True, "anchor_at": "2026-01-01T00:00:00+00:00"},
        {"kind": "weekly", "timezone": "UTC"},
        "daily",
    ],
)
def test_invalid_schedule_objects_are_rejected(data):
    with pytest.raises(ScheduleError):
        parse_schedule(data)


def test_daily_is_computed_in_the_local_zone():
    schedule = parse_schedule({"kind": "daily", "timezone": "Europe/Moscow", "local_time": "03:00"})
    assert latest_due(schedule, utc(2026, 5, 1), utc(2026, 5, 3, 12)) == utc(2026, 5, 3, 0)
    assert latest_due(schedule, utc(2026, 5, 3, 0), utc(2026, 5, 3, 12)) is None  # слот не повторяется
    assert [o.due_at for o in upcoming(schedule, utc(2026, 5, 3, 0), 2)] == [utc(2026, 5, 4, 0), utc(2026, 5, 5, 0)]


def test_missed_slots_collapse_into_one_catch_up():
    schedule = cron("0 * * * *")
    assert latest_due(schedule, utc(2026, 1, 1), utc(2026, 3, 1, 10, 30)) == utc(2026, 3, 1, 10)


def test_day_of_month_and_weekday_are_ored_when_both_restricted():
    schedule = cron("0 0 13 * 5")  # 13-е ИЛИ пятница
    days = [o.due_at.day for o in upcoming(schedule, utc(2026, 10, 1), 4)]
    assert days == [2, 9, 13, 16]
    assert [o.due_at.day for o in upcoming(cron("0 0 13 * *"), utc(2026, 10, 1), 2)] == [13, 13]
    both_star = cron("0 0 */2 * *")
    assert [o.due_at.day for o in upcoming(both_star, utc(2026, 10, 1), 3)] == [3, 5, 7]


def test_nonexistent_local_time_is_skipped_with_a_marker():
    schedule = parse_schedule({"kind": "daily", "timezone": "America/New_York", "local_time": "02:30"})
    shown = upcoming(schedule, utc(2026, 3, 7, 12), 3)
    assert [(o.local, o.marker) for o in shown] == [
        ("2026-03-08 02:30", "skipped_dst_gap"),
        ("2026-03-09 02:30", None),
        ("2026-03-10 02:30", None),
        ("2026-03-11 02:30", None),
    ]
    assert sum(o.due_at is not None for o in shown) == 3
    assert latest_due(schedule, utc(2026, 3, 8, 0), utc(2026, 3, 9, 0)) is None  # 8 марта слота нет


def test_ambiguous_local_time_runs_once_on_the_first_occurrence():
    schedule = parse_schedule({"kind": "daily", "timezone": "America/New_York", "local_time": "01:30"})
    day = [o for o in upcoming(schedule, utc(2026, 10, 31, 12), 3) if o.local.startswith("2026-11-01")]
    assert len(day) == 1 and day[0].marker == "ambiguous_first_utc" and day[0].due_at == utc(2026, 11, 1, 5, 30)
    assert latest_due(schedule, utc(2026, 11, 1, 5, 31), utc(2026, 11, 2, 4)) is None  # второго вхождения (06:30 UTC) нет


def test_interval_counts_elapsed_utc_seconds_across_dst():
    anchor = "2026-03-07T12:00:00+00:00"
    schedule = parse_schedule({"kind": "interval", "timezone": "America/New_York", "seconds": 6 * 3600, "anchor_at": anchor})
    slots = [o.due_at for o in upcoming(schedule, utc(2026, 3, 7, 12), 6)]
    assert all(b - a == timedelta(hours=6) for a, b in zip(slots, slots[1:], strict=False))
    assert latest_due(schedule, utc(2026, 3, 8, 0), utc(2026, 3, 9, 1)) == utc(2026, 3, 9, 0)
    assert latest_due(schedule, utc(2026, 1, 1), utc(2026, 3, 7, 11)) is None  # до якоря слотов нет
    assert upcoming(schedule, utc(2026, 1, 1), 1)[0].due_at == utc(2026, 3, 7, 12)


def test_feb_29_cron_is_found_within_the_scan_window():
    assert upcoming(cron("0 0 29 2 *"), utc(2026, 1, 1), 1)[0].due_at == utc(2028, 2, 29)


def test_the_end_of_representable_dates_is_not_a_crash():
    end = datetime(9999, 12, 30, 12, tzinfo=UTC)
    assert upcoming(cron("0 0 * * *"), end) == []
    assert latest_due(cron("0 0 * * *"), end, end + timedelta(days=1)) is None or isinstance(latest_due(cron("0 0 * * *"), end, end + timedelta(days=1)), datetime)
