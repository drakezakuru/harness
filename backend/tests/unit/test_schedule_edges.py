"""Граничные случаи services/schedule: поля ошибок, границы окна latest_due, якорь interval, сортировка слотов."""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from swarmdeck.services.schedule import (
    CronFields,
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


def interval(seconds=3600, anchor="2026-01-01T00:00:00+00:00", tz="UTC"):
    return parse_schedule({"kind": "interval", "timezone": tz, "seconds": seconds, "anchor_at": anchor})


def test_schedule_error_message_contains_field():
    error = ScheduleError("seconds", "плохо")
    assert str(error) == "seconds: плохо" and error.field == "seconds"


@pytest.mark.parametrize("expression", [None, 123, ["0 0 * * *"], "x" * 121, ""])
def test_cron_expression_must_be_a_short_string(expression):
    with pytest.raises(ScheduleError) as excinfo:
        parse_cron(expression)
    assert excinfo.value.field == "expression"


@pytest.mark.parametrize(
    "expression,field",
    [
        ("abc * * * *", "minute"),
        ("-5 * * * *", "minute"),
        ("12345 * * * *", "minute"),  # не более 4 цифр
        ("1/5 * * * *", "minute"),  # шаг после одиночного числа
        ("*/00 * * * *", "minute"),  # нулевой шаг с ведущим нулём
        ("* -1 * * *", "hour"),
        ("0 0 0 * *", "day_of_month"),
        ("0 0 * 0 *", "month"),
        ("0 0 * * 9", "day_of_week"),
    ],
)
def test_cron_field_errors_point_at_the_field(expression, field):
    with pytest.raises(ScheduleError) as excinfo:
        parse_cron(expression)
    assert excinfo.value.field == field


def test_cron_field_error_messages():
    with pytest.raises(ScheduleError, match="ожидалось число"):
        parse_cron("abc * * * *")
    with pytest.raises(ScheduleError, match="шаг допустим только после"):
        parse_cron("1/5 * * * *")
    with pytest.raises(ScheduleError, match="шаг должен быть больше нуля"):
        parse_cron("*/00 * * * *")
    with pytest.raises(ScheduleError, match="допустимо 1–31"):
        parse_cron("0 0 0 * *")


def test_impossible_day_is_checked_against_selected_months():
    with pytest.raises(ScheduleError, match="такого дня нет"):
        parse_cron("0 0 31 11 *")
    parse_cron("0 0 31 1 *")  # в январе бывает
    parse_cron("0 0 30 2 1")  # задан день недели — действует «или», проверка дня не применяется


def test_cron_field_edge_syntax():
    assert parse_cron("0-59/20 * * * *").minutes == {0, 20, 40}
    assert parse_cron("0-5/10 * * * *").minutes == {0}  # шаг больше диапазона
    assert parse_cron("0 0 * * */2").weekdays == {0, 2, 4, 6}
    assert parse_cron("0\t0   *  * *").minutes == {0}  # табы и лишние пробелы


def test_cron_restricted_flags_follow_the_field_text():
    fields = parse_cron("0 0 */2 * 1-5")
    assert fields.days_restricted is False and fields.weekdays_restricted is True
    fields = parse_cron("0 0 1-10 * *")
    assert fields.days_restricted is True and fields.weekdays_restricted is False
    fields = parse_cron("0 0 * * *")
    assert fields.days_restricted is False and fields.weekdays_restricted is False


def test_cron_fields_matches_semantics():
    full_days, full_months = frozenset(range(1, 32)), frozenset(range(1, 13))
    every = CronFields(frozenset({0}), frozenset({0}), full_days, full_months, frozenset(range(7)), False, False)
    assert every.matches(date(2026, 1, 13))
    march_only = CronFields(frozenset({0}), frozenset({0}), full_days, frozenset({3}), frozenset(range(7)), False, False)
    assert march_only.matches(date(2026, 3, 13)) and not march_only.matches(date(2026, 4, 13))
    and_fields = CronFields(frozenset({0}), frozenset({0}), frozenset({13}), full_months, frozenset(range(7)), False, False)
    assert and_fields.matches(date(2026, 1, 13)) and not and_fields.matches(date(2026, 1, 14))
    sunday = CronFields(frozenset({0}), frozenset({0}), full_days, full_months, frozenset({0}), False, True)
    assert sunday.matches(date(2026, 10, 4)) and not sunday.matches(date(2026, 10, 5))  # 0 = воскресенье
    or_fields = CronFields(frozenset({0}), frozenset({0}), frozenset({13}), full_months, frozenset({5}), True, True)
    assert or_fields.matches(date(2026, 11, 13))  # 13-е и пятница одновременно
    assert or_fields.matches(date(2026, 11, 6))  # только пятница
    assert not or_fields.matches(date(2026, 11, 14))  # ни то ни другое


@pytest.mark.parametrize("data", [None, 42, ["daily"]])
def test_schedule_object_must_be_a_mapping(data):
    with pytest.raises(ScheduleError) as excinfo:
        parse_schedule(data)
    assert excinfo.value.field == "schedule"


def test_unknown_kind_reports_kind_field():
    with pytest.raises(ScheduleError) as excinfo:
        parse_schedule({"kind": "hourly", "timezone": "UTC"})
    assert excinfo.value.field == "kind"


def test_exact_keys_reports_the_offending_field():
    with pytest.raises(ScheduleError) as excinfo:
        parse_schedule({"kind": "daily", "timezone": "UTC"})
    assert excinfo.value.field == "local_time"
    with pytest.raises(ScheduleError) as excinfo:
        parse_schedule({"kind": "daily", "timezone": "UTC", "local_time": "09:00", "note": "x"})
    assert excinfo.value.field == "note"
    with pytest.raises(ScheduleError) as excinfo:
        parse_schedule({"kind": "interval", "timezone": "UTC", "seconds": 3600})
    assert excinfo.value.field == "anchor_at"


def test_daily_time_boundaries():
    schedule = parse_schedule({"kind": "daily", "timezone": "UTC", "local_time": "00:00"})
    assert schedule.kind == "daily" and schedule.seconds is None and schedule.anchor_at is None
    assert schedule.cron.hours == {0} and schedule.cron.minutes == {0}
    schedule = parse_schedule({"kind": "daily", "timezone": "UTC", "local_time": "23:59"})
    assert schedule.cron.hours == {23} and schedule.cron.minutes == {59}
    for bad in ("23:60", "12:345", 900):
        with pytest.raises(ScheduleError) as excinfo:
            parse_schedule({"kind": "daily", "timezone": "UTC", "local_time": bad})
        assert excinfo.value.field == "local_time"


def test_timezone_validation():
    for bad in ("GMT", "utc", "", 123):
        with pytest.raises(ScheduleError) as excinfo:
            parse_schedule({"kind": "daily", "timezone": bad, "local_time": "09:00"})
        assert excinfo.value.field == "timezone"
    schedule = parse_schedule({"kind": "daily", "timezone": "Europe/Moscow", "local_time": "09:00"})
    assert schedule.zone == ZoneInfo("Europe/Moscow")


def test_interval_seconds_bounds():
    for ok in (3600, 366 * 86400):  # ровно минимум и ровно максимум
        schedule = parse_schedule({"kind": "interval", "timezone": "UTC", "seconds": ok, "anchor_at": "2026-01-01T00:00:00+00:00"})
        assert schedule.seconds == ok
    for bad in (366 * 86400 + 60, 3600.0):  # выше максимума; float не int
        with pytest.raises(ScheduleError) as excinfo:
            parse_schedule({"kind": "interval", "timezone": "UTC", "seconds": bad, "anchor_at": "2026-01-01T00:00:00+00:00"})
        assert excinfo.value.field == "seconds"


def test_anchor_at_must_be_an_aware_datetime():
    base = {"kind": "interval", "timezone": "UTC", "seconds": 3600}
    for bad in ("not-a-date", "2026-13-01T00:00:00+00:00", datetime(2026, 1, 1), 123):
        with pytest.raises(ScheduleError) as excinfo:
            parse_schedule(base | {"anchor_at": bad})
        assert excinfo.value.field == "anchor_at"


def test_anchor_at_is_normalized_to_utc():
    schedule = interval(anchor="2026-01-01T06:00:00+03:00")
    assert schedule.anchor_at == utc(2026, 1, 1, 3)
    schedule = interval(anchor=datetime(2026, 1, 1, 6, tzinfo=ZoneInfo("Europe/Moscow")))
    assert schedule.anchor_at == utc(2026, 1, 1, 3)


def test_upcoming_interval_local_time_uses_schedule_zone():
    schedule = interval(seconds=86400, tz="Europe/Moscow")
    first = upcoming(schedule, utc(2026, 1, 1, 0), 1)[0]
    assert first.due_at == utc(2026, 1, 2, 0) and first.local == "2026-01-02 03:00" and first.marker is None


def test_upcoming_interval_anchor_alignment():
    schedule = interval()
    assert upcoming(schedule, utc(2025, 12, 31, 23, 59, 59), 1)[0].due_at == utc(2026, 1, 1, 0)  # секунда до якоря
    assert upcoming(schedule, utc(2026, 1, 1, 0), 1)[0].due_at == utc(2026, 1, 1, 1)  # ровно якорь — следующий слот


def test_upcoming_interval_past_the_last_representable_date():
    assert upcoming(interval(), datetime.max.replace(tzinfo=UTC)) == []


def test_upcoming_default_count_is_five():
    schedule = parse_schedule({"kind": "daily", "timezone": "UTC", "local_time": "03:00"})
    shown = upcoming(schedule, utc(2026, 1, 1))
    assert len(shown) == 5 and shown[0].due_at == utc(2026, 1, 1, 3) and shown[0].local == "2026-01-01 03:00"


def test_upcoming_orders_slots_within_a_day():
    shown = upcoming(cron("30 1,12 * * *"), utc(2026, 1, 1, 0), 3)
    assert [o.due_at for o in shown] == [utc(2026, 1, 1, 1, 30), utc(2026, 1, 1, 12, 30), utc(2026, 1, 2, 1, 30)]


def test_upcoming_sunday_is_weekday_zero():
    shown = upcoming(cron("0 0 * * 0"), utc(2026, 10, 1), 2)
    assert [o.due_at for o in shown] == [utc(2026, 10, 4), utc(2026, 10, 11)]


def test_upcoming_drops_gap_slots_already_in_the_past():
    schedule = parse_schedule({"kind": "daily", "timezone": "America/New_York", "local_time": "02:30"})
    shown = upcoming(schedule, utc(2026, 3, 8, 12), 2)  # окно перевода часов этого дня уже позади
    assert [o.local for o in shown] == ["2026-03-09 02:30", "2026-03-10 02:30"]
    assert all(o.marker is None for o in shown)


def test_upcoming_sorts_real_slots_before_gap_markers_within_a_day():
    schedule = cron("30 2,3 8 3 *", tz="America/New_York")
    shown = upcoming(schedule, utc(2026, 3, 1), 2)
    assert [(o.local, o.due_at, o.marker) for o in shown] == [
        ("2026-03-08 03:30", utc(2026, 3, 8, 7, 30), None),  # реальный слот раньше помеченного
        ("2026-03-08 02:30", None, "skipped_dst_gap"),  # пропущенный идёт следом и не считается
        ("2027-03-08 02:30", utc(2027, 3, 8, 7, 30), None),  # в 2027 перевод часов позже, слот существует
    ]


def test_latest_due_rejects_empty_window():
    daily = parse_schedule({"kind": "daily", "timezone": "UTC", "local_time": "03:00"})
    assert latest_due(daily, utc(2026, 5, 3), utc(2026, 5, 3)) is None  # until == after
    assert latest_due(daily, utc(2026, 5, 4), utc(2026, 5, 3)) is None  # until < after
    assert latest_due(interval(), utc(2026, 1, 1, 1), utc(2026, 1, 1, 1)) is None


def test_latest_due_interval_window_boundaries():
    schedule = interval()
    assert latest_due(schedule, utc(2025, 12, 1), utc(2026, 1, 1, 0)) == utc(2026, 1, 1, 0)  # якорь внутри окна
    assert latest_due(schedule, utc(2026, 1, 1, 0), utc(2026, 1, 1, 3)) == utc(2026, 1, 1, 3)  # until включительно
    assert latest_due(schedule, utc(2026, 1, 1, 3), utc(2026, 1, 1, 3, 30)) is None  # слот == after исключается
    assert latest_due(schedule, utc(2026, 1, 1, 3), utc(2026, 1, 1, 5)) == utc(2026, 1, 1, 5)


def test_latest_due_picks_the_latest_slot_inside_the_window():
    schedule = cron("0 10,20 * * *")
    assert latest_due(schedule, utc(2026, 1, 1, 0), utc(2026, 1, 1, 15)) == utc(2026, 1, 1, 10)  # 20:00 за окном


def test_latest_due_daily_boundary_until_is_inclusive():
    daily = parse_schedule({"kind": "daily", "timezone": "UTC", "local_time": "03:00"})
    assert latest_due(daily, utc(2026, 5, 2, 3), utc(2026, 5, 3, 3)) == utc(2026, 5, 3, 3)
    assert latest_due(daily, utc(2026, 5, 3, 3), utc(2026, 5, 4, 2)) is None


def test_latest_due_converts_arguments_to_utc():
    daily = parse_schedule({"kind": "daily", "timezone": "UTC", "local_time": "03:00"})
    moscow = ZoneInfo("Europe/Moscow")
    after = datetime(2026, 5, 3, 3, 0, tzinfo=moscow)  # 2026-05-03 00:00 UTC
    until = datetime(2026, 5, 4, 4, 0, tzinfo=moscow)  # 2026-05-04 01:00 UTC
    assert latest_due(daily, after, until) == utc(2026, 5, 3, 3)
