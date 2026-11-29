"""Расписания Wire v0.2 (daily / interval / cron): разбор, ближайшие и последний пропущенный запуск.

Чистые функции без БД. Время — только aware UTC наружу. Календарные расписания (daily, cron) считаются в IANA-часовом поясе:
несуществующее местное время (окно перевода часов) пропускается с пометкой, неоднозначное — только первое вхождение.
Interval — секунды UTC от якоря, переводы часов его не сдвигают."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MIN_INTERVAL_SECONDS = 3600
MAX_INTERVAL_SECONDS = 366 * 86400  # год; больше — не расписание, а опечатка, и сложение дат уходило бы за предел
_MAX_SCAN_DAYS = 366 * 8  # 29 февраля раз в 4 года укладывается с запасом
_DIGITS = re.compile(r"[0-9]{1,4}")
_LOCAL_TIME = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")
_FIELD_LIMITS = (("minute", 0, 59), ("hour", 0, 23), ("day_of_month", 1, 31), ("month", 1, 12), ("day_of_week", 0, 6))


class ScheduleError(ValueError):
    """Невалидное расписание; `field` указывает на поле для `validation_error`."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(f"{field}: {message}")
        self.field = field


@dataclass(frozen=True)
class CronFields:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0 = воскресенье
    days_restricted: bool
    weekdays_restricted: bool

    def matches(self, day: date) -> bool:
        if day.month not in self.months:
            return False
        in_day, in_weekday = day.day in self.days, (day.weekday() + 1) % 7 in self.weekdays
        if self.days_restricted and self.weekdays_restricted:
            return in_day or in_weekday  # POSIX: оба поля заданы — «или»
        return in_day and in_weekday


@dataclass(frozen=True)
class Schedule:
    kind: str  # daily | interval | cron
    timezone: str
    cron: CronFields | None = None
    seconds: int | None = None
    anchor_at: datetime | None = None

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


@dataclass(frozen=True)
class Occurrence:
    local: str  # местное время «YYYY-MM-DD HH:mm» (для редактора)
    due_at: datetime | None  # UTC; None — слот пропущен (окно перевода часов)
    marker: str | None  # skipped_dst_gap | ambiguous_first_utc | None


def _zone(name: Any) -> str:
    if not isinstance(name, str) or not name or "/" not in name and name != "UTC":
        raise ScheduleError("timezone", "нужен IANA-пояс, например Europe/Moscow")
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ScheduleError("timezone", "неизвестный часовой пояс") from None
    return name


def _number(text: str, field: str) -> int:
    if not _DIGITS.fullmatch(text):
        raise ScheduleError(field, "ожидалось число")
    return int(text)


def _parse_field(text: str, name: str, low: int, high: int) -> frozenset[int]:
    values: set[int] = set()
    for part in text.split(","):
        base, slash, step_text = part.partition("/")
        step = _number(step_text, name) if slash else 1
        if step < 1:
            raise ScheduleError(name, "шаг должен быть больше нуля")
        if base == "*":
            start, end = low, high
        elif "-" in base:
            first, _, last = base.partition("-")
            start, end = _number(first, name), _number(last, name)
        elif slash:
            raise ScheduleError(name, "шаг допустим только после «*» или диапазона")
        else:
            start = end = _number(base, name)
        if not low <= start <= end <= high:
            raise ScheduleError(name, f"допустимо {low}–{high}")
        values.update(range(start, end + 1, step))
    return frozenset(values)


def parse_cron(expression: Any) -> CronFields:
    if not isinstance(expression, str) or len(expression) > 120:
        raise ScheduleError("expression", "нужна строка из 5 полей")
    parts = expression.split()
    if len(parts) != 5:
        raise ScheduleError("expression", "ровно 5 полей: минута час день месяц день_недели")
    sets = [_parse_field(text, name, low, high) for text, (name, low, high) in zip(parts, _FIELD_LIMITS, strict=True)]
    fields = CronFields(
        sets[0], sets[1], sets[2], sets[3], sets[4],
        days_restricted=not parts[2].startswith("*"), weekdays_restricted=not parts[4].startswith("*"),
    )
    if fields.days_restricted and not fields.weekdays_restricted:  # «31 февраля» принималось и молча не срабатывало никогда
        longest = {2: 29, 4: 30, 6: 30, 9: 30, 11: 30}
        if min(fields.days) > max(longest.get(month, 31) for month in fields.months):
            raise ScheduleError("expression", "такого дня нет ни в одном из выбранных месяцев")
    return fields


def _exact_keys(data: Mapping[str, Any], keys: set[str]) -> None:
    extra = set(data) - keys
    missing = keys - set(data)
    if extra or missing:
        raise ScheduleError(sorted(extra | missing)[0], "неизвестное или отсутствующее поле")


def parse_schedule(data: Any) -> Schedule:
    """Разбор объекта Schedule из Wire; любое отклонение — `ScheduleError`."""
    if not isinstance(data, Mapping):
        raise ScheduleError("schedule", "нужен объект")
    kind = data.get("kind")
    if kind == "daily":
        _exact_keys(data, {"kind", "timezone", "local_time"})
        match = _LOCAL_TIME.fullmatch(data["local_time"]) if isinstance(data["local_time"], str) else None
        if match is None:
            raise ScheduleError("local_time", "формат HH:mm")
        hour, minute = int(match[1]), int(match[2])
        cron = CronFields(
            frozenset({minute}), frozenset({hour}), frozenset(range(1, 32)), frozenset(range(1, 13)), frozenset(range(7)),
            days_restricted=False, weekdays_restricted=False,
        )
        return Schedule("daily", _zone(data["timezone"]), cron=cron)
    if kind == "interval":
        _exact_keys(data, {"kind", "timezone", "seconds", "anchor_at"})
        seconds, anchor = data["seconds"], data["anchor_at"]
        if type(seconds) is not int or not MIN_INTERVAL_SECONDS <= seconds <= MAX_INTERVAL_SECONDS or seconds % 60:
            raise ScheduleError("seconds", "от 3600 до года (31622400) и кратно 60")
        if isinstance(anchor, str):
            try:
                anchor = datetime.fromisoformat(anchor)
            except ValueError:
                raise ScheduleError("anchor_at", "нужно время ISO 8601") from None
        if not isinstance(anchor, datetime) or anchor.tzinfo is None:
            raise ScheduleError("anchor_at", "нужно время с часовым поясом")
        return Schedule("interval", _zone(data["timezone"]), seconds=seconds, anchor_at=anchor.astimezone(UTC))
    if kind == "cron":
        _exact_keys(data, {"kind", "timezone", "expression"})
        return Schedule("cron", _zone(data["timezone"]), cron=parse_cron(data["expression"]))
    raise ScheduleError("kind", "daily, interval или cron")


def _day_entries(schedule: Schedule, day: date) -> list[Occurrence]:
    cron, zone = schedule.cron, schedule.zone
    assert cron is not None
    entries: list[Occurrence] = []
    for hour in sorted(cron.hours):
        for minute in sorted(cron.minutes):
            naive = datetime(day.year, day.month, day.day, hour, minute)
            first = naive.replace(tzinfo=zone, fold=0).astimezone(UTC)
            local = naive.strftime("%Y-%m-%d %H:%M")
            if first.astimezone(zone).replace(tzinfo=None) != naive:
                entries.append(Occurrence(local, None, "skipped_dst_gap"))
                continue
            second = naive.replace(tzinfo=zone, fold=1).astimezone(UTC)
            entries.append(Occurrence(local, first, "ambiguous_first_utc" if second != first else None))
    return entries


def _calendar_days(start: date, stop: date, *, backwards: bool = False):
    span = (stop - start).days
    rng = range(span, -1, -1) if backwards else range(span + 1)
    for offset in rng:
        yield start + timedelta(days=offset)


def _interval_slot(schedule: Schedule, index: int) -> datetime:
    assert schedule.anchor_at is not None and schedule.seconds is not None
    return schedule.anchor_at + timedelta(seconds=schedule.seconds * index)


def latest_due(schedule: Schedule, after: datetime, until: datetime) -> datetime | None:
    try:
        return _latest_due(schedule, after, until)
    except OverflowError:
        return None


def _latest_due(schedule: Schedule, after: datetime, until: datetime) -> datetime | None:
    """Самый поздний слот в (after, until] — пропущенные раньше него сводятся в один catch-up."""
    after, until = after.astimezone(UTC), until.astimezone(UTC)
    if until <= after:
        return None
    if schedule.kind == "interval":
        assert schedule.anchor_at is not None and schedule.seconds is not None
        index = int((until - schedule.anchor_at).total_seconds() // schedule.seconds)
        if index < 0:
            return None
        slot = _interval_slot(schedule, index)
        return slot if after < slot <= until else None
    zone = schedule.zone
    last = until.astimezone(zone).date()
    first = max(after.astimezone(zone).date() - timedelta(days=1), last - timedelta(days=_MAX_SCAN_DAYS))
    assert schedule.cron is not None
    for day in _calendar_days(first, last, backwards=True):
        if not schedule.cron.matches(day):
            continue
        slots = sorted((e.due_at for e in _day_entries(schedule, day) if e.due_at is not None), reverse=True)
        for slot in slots:
            if after < slot <= until:
                return slot
    return None


def upcoming(schedule: Schedule, after: datetime, count: int = 5) -> list[Occurrence]:
    try:
        return _upcoming(schedule, after, count)
    except OverflowError:  # конец представимых дат: слотов дальше нет
        return []


def _upcoming(schedule: Schedule, after: datetime, count: int) -> list[Occurrence]:
    """Следующие `count` слотов UTC+местное время; пропущенные слоты (окно перевода часов) идут с пометкой и не считаются."""
    after = after.astimezone(UTC)
    if schedule.kind == "interval":
        assert schedule.anchor_at is not None and schedule.seconds is not None
        index = max(0, int((after - schedule.anchor_at).total_seconds() // schedule.seconds) + 1)
        zone = schedule.zone
        return [
            Occurrence(slot.astimezone(zone).strftime("%Y-%m-%d %H:%M"), slot, None)
            for slot in (_interval_slot(schedule, index + i) for i in range(count))
        ]
    assert schedule.cron is not None
    zone = schedule.zone
    first = after.astimezone(zone).date() - timedelta(days=1)
    result: list[Occurrence] = []
    due = 0
    for day in _calendar_days(first, first + timedelta(days=_MAX_SCAN_DAYS)):
        if not schedule.cron.matches(day):
            continue
        for entry in sorted(_day_entries(schedule, day), key=lambda e: (e.due_at or datetime.max.replace(tzinfo=UTC), e.local)):
            if entry.due_at is not None and entry.due_at <= after:
                continue
            if entry.due_at is None and datetime.fromisoformat(entry.local.replace(" ", "T")).replace(tzinfo=zone) <= after:
                continue
            result.append(entry)
            if entry.due_at is not None:
                due += 1
            if due == count:
                return result
    return result
