"""Independent MIT/stdlib cron schedule schema, validation, and DST math (S138-09)."""

from __future__ import annotations

from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import json
import re
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

VALID_DAYS: tuple[str, ...] = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
_DAY_INDEX: dict[str, int] = {day: idx for idx, day in enumerate(VALID_DAYS)}

VALID_CATCH_UP_POLICIES: frozenset[str] = frozenset({"none", "latest", "all"})
VALID_DELIVERY_MODES: frozenset[str] = frozenset({"local", "telegram"})

DEFAULT_AT = "09:00"
DEFAULT_MAX_CATCH_UP = 50
DEFAULT_GRACE_SECONDS = 60
DEFAULT_CATCH_UP_WINDOW_SECONDS = 3600
CATCH_UP_BLOCKED_SOURCES: frozenset[str] = frozenset({"import", "sync", "profile_switch"})

_SPEC_FIELDS: frozenset[str] = frozenset(
    {"enabled", "rrule", "at", "tzid", "budget", "catch_up", "catch_up_window_seconds", "delivery"}
)
_BUDGET_FIELDS: frozenset[str] = frozenset({"seconds", "steps", "cycles"})
_FORBIDDEN_ZONES: frozenset[str] = frozenset({"localtime", "posixrules"})
_FORBIDDEN_ZONE_PREFIXES: tuple[str, ...] = ("right/", "posix/")
_TZID_RE = re.compile(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*", re.ASCII)
_AT_RE = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])", re.ASCII)

CatchUpPolicy = Literal["none", "latest", "all"]
DeliveryMode = Literal["local", "telegram"]

__all__ = [
    "CATCH_UP_BLOCKED_SOURCES",
    "CatchUpPolicy",
    "CronBudget",
    "CronSpec",
    "CronValidationError",
    "DEFAULT_AT",
    "DEFAULT_CATCH_UP_WINDOW_SECONDS",
    "DEFAULT_GRACE_SECONDS",
    "DEFAULT_MAX_CATCH_UP",
    "DeliveryMode",
    "VALID_CATCH_UP_POLICIES",
    "VALID_DAYS",
    "VALID_DELIVERY_MODES",
    "due_occurrences",
    "is_catch_up_blocked",
    "next_fire_after",
    "parse_cron_json",
    "parse_cron_spec",
    "validate_cron_metadata",
]


class CronValidationError(ValueError):
    """Raised when cron metadata or schedule inputs fail validation.

    Stores static error codes in ``issues`` without echoing untrusted input values.
    """

    def __init__(self, issues: tuple[str, ...] | list[str] | str) -> None:
        if isinstance(issues, str):
            normalized = (issues,)
        else:
            normalized = tuple(issues)
        self.issues: tuple[str, ...] = normalized
        super().__init__(", ".join(normalized))


def _is_positive_int(value: object) -> bool:
    return type(value) is int and value > 0


@dataclass(frozen=True, slots=True)
class CronBudget:
    """A20 physical execution budget: positive integer seconds and/or steps."""

    seconds: int | None = None
    steps: int | None = None

    def __post_init__(self) -> None:
        if self.seconds is None and self.steps is None:
            raise CronValidationError("budget.required")
        for value in (self.seconds, self.steps):
            if value is not None and not _is_positive_int(value):
                raise CronValidationError("budget.positive-integers")

    def to_dict(self) -> dict[str, int]:
        out: dict[str, int] = {}
        if self.seconds is not None:
            out["seconds"] = self.seconds
        if self.steps is not None:
            out["steps"] = self.steps
        return out


def _normalize_rrule(value: object) -> str | None:
    # RFC 5545 §3.3.10 narrow subset; longest valid string is
    # "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR,SA,SU" (38 chars).
    if type(value) is not str or len(value) > 38 or not value.isascii():
        return None
    rule = value.upper()
    if rule in {"FREQ=DAILY", "FREQ=WEEKLY"}:
        return rule
    prefix = "FREQ=WEEKLY;BYDAY="
    if not rule.startswith(prefix):
        return None
    days = rule[len(prefix):].split(",")
    if len(days) != len(set(days)) or any(day not in _DAY_INDEX for day in days):
        return None
    canonical = ",".join(day for day in VALID_DAYS if day in days)
    return prefix + canonical


def _parse_at(value: object) -> tuple[int, int] | None:
    if type(value) is not str or not value.isascii():
        return None
    match = _AT_RE.fullmatch(value)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2))


def _valid_zone_name(value: object, zones: AbstractSet[str] | None) -> bool:
    if type(value) is not str or not value.isascii():
        return False
    if _TZID_RE.fullmatch(value) is None:
        return False
    if value in _FORBIDDEN_ZONES or value.startswith(_FORBIDDEN_ZONE_PREFIXES):
        return False
    if zones is not None:
        if value not in zones:
            return False
    elif value not in available_timezones():
        return False
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


@dataclass(frozen=True, slots=True)
class CronSpec:
    """Validated local cron job specification (disabled by default)."""

    rrule: str
    tzid: str
    budget: CronBudget
    at: str = DEFAULT_AT
    enabled: bool = False
    catch_up: CatchUpPolicy = "none"
    delivery: DeliveryMode = "local"
    catch_up_window_seconds: int | None = None

    def __post_init__(self) -> None:
        errors: list[str] = []
        if type(self.enabled) is not bool:
            errors.append("enabled.boolean")
        normalized_rule = _normalize_rrule(self.rrule)
        if normalized_rule is None:
            errors.append("rrule.unsupported")
        if _parse_at(self.at) is None:
            errors.append("at.invalid")
        if not _valid_zone_name(self.tzid, None):
            errors.append("tzid.unknown")
        if not isinstance(self.budget, CronBudget):
            errors.append("budget.required")
        if type(self.catch_up) is not str or self.catch_up not in VALID_CATCH_UP_POLICIES:
            errors.append("catch_up.invalid")
        if self.catch_up_window_seconds is not None and (
            type(self.catch_up_window_seconds) is not int or self.catch_up_window_seconds < 0
        ):
            errors.append("catch_up.window_invalid")
        if type(self.delivery) is not str or self.delivery not in VALID_DELIVERY_MODES:
            errors.append("delivery.invalid")
        if errors:
            raise CronValidationError(errors)
        if normalized_rule is not None and normalized_rule != self.rrule:
            object.__setattr__(self, "rrule", normalized_rule)

    @property
    def time_of_day(self) -> time:
        parsed = _parse_at(self.at)
        assert parsed is not None
        return time(parsed[0], parsed[1])

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.tzid)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "enabled": self.enabled,
            "rrule": self.rrule,
            "at": self.at,
            "tzid": self.tzid,
            "budget": self.budget.to_dict(),
            "catch_up": self.catch_up,
            "delivery": self.delivery,
        }
        if self.catch_up_window_seconds is not None:
            out["catch_up_window_seconds"] = self.catch_up_window_seconds
        return out


def parse_cron_spec(
    data: object,
    *,
    zones: AbstractSet[str] | None = None,
) -> CronSpec:
    """Parse and strictly validate a decoded cron metadata mapping."""
    if type(data) is not dict:
        raise CronValidationError("spec.object")

    errors: list[str] = []
    if data.keys() - _SPEC_FIELDS:
        errors.append("spec.unknown-field")

    enabled = False
    if "enabled" in data:
        raw_enabled = data["enabled"]
        if type(raw_enabled) is not bool:
            errors.append("enabled.boolean")
        else:
            enabled = raw_enabled

    normalized_rule = _normalize_rrule(data.get("rrule"))
    if normalized_rule is None:
        errors.append("rrule.unsupported")

    at = DEFAULT_AT
    if "at" in data:
        raw_at = data["at"]
        if _parse_at(raw_at) is None:
            errors.append("at.invalid")
        else:
            assert type(raw_at) is str
            at = raw_at

    tzid = data.get("tzid")
    if not _valid_zone_name(tzid, zones):
        errors.append("tzid.unknown")

    raw_budget = data.get("budget")
    budget: CronBudget | None = None
    if type(raw_budget) is not dict or not raw_budget:
        errors.append("budget.required")
    else:
        if raw_budget.keys() - _BUDGET_FIELDS:
            errors.append("budget.unknown-limit")
        if "steps" in raw_budget and "cycles" in raw_budget:
            errors.append("budget.duplicate-steps")
        known_values = [
            value for key, value in raw_budget.items() if key in _BUDGET_FIELDS
        ]
        if any(not _is_positive_int(value) for value in known_values):
            errors.append("budget.positive-integers")
        if not errors or not any(err.startswith("budget.") for err in errors):
            if raw_budget.keys() <= _BUDGET_FIELDS:
                budget = CronBudget(
                    seconds=raw_budget.get("seconds"),
                    steps=raw_budget.get("steps", raw_budget.get("cycles")),
                )

    catch_up: CatchUpPolicy = "none"
    if "catch_up" in data:
        raw_catch_up = data["catch_up"]
        if type(raw_catch_up) is not str or raw_catch_up not in VALID_CATCH_UP_POLICIES:
            errors.append("catch_up.invalid")
        else:
            catch_up = raw_catch_up  # type: ignore[assignment]

    catch_up_window_seconds: int | None = None
    if "catch_up_window_seconds" in data:
        raw_window = data["catch_up_window_seconds"]
        if raw_window is not None:
            if type(raw_window) is not int or raw_window < 0:
                errors.append("catch_up.window_invalid")
            else:
                catch_up_window_seconds = raw_window

    delivery: DeliveryMode = "local"
    if "delivery" in data:
        raw_delivery = data["delivery"]
        if type(raw_delivery) is not str or raw_delivery not in VALID_DELIVERY_MODES:
            errors.append("delivery.invalid")
        else:
            delivery = raw_delivery  # type: ignore[assignment]

    if errors:
        raise CronValidationError(errors)

    assert normalized_rule is not None
    assert type(tzid) is str
    assert budget is not None
    return CronSpec(
        rrule=normalized_rule,
        tzid=tzid,
        budget=budget,
        at=at,
        enabled=enabled,
        catch_up=catch_up,
        delivery=delivery,
        catch_up_window_seconds=catch_up_window_seconds,
    )


def validate_cron_metadata(
    data: object,
    *,
    zones: AbstractSet[str] | None = None,
) -> CronSpec:
    """Validate raw cron metadata or an existing CronSpec against IANA zones."""
    if isinstance(data, CronSpec):
        if not _valid_zone_name(data.tzid, zones):
            raise CronValidationError("tzid.unknown")
        return data
    return parse_cron_spec(data, zones=zones)


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise CronValidationError("json.duplicate-key")
        result[key] = value
    return result


def _reject_nonfinite_json(_token: str) -> object:
    raise CronValidationError("json.invalid")


def parse_cron_json(
    raw: str | bytes | bytearray,
    *,
    zones: AbstractSet[str] | None = None,
) -> CronSpec:
    """Decode JSON strictly (rejecting duplicate keys before dict creation) into CronSpec."""
    if not isinstance(raw, (str, bytes, bytearray)):
        raise CronValidationError("json.invalid")
    try:
        decoded = json.loads(
            raw,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_nonfinite_json,
        )
    except CronValidationError:
        raise
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise CronValidationError("json.invalid") from None
    return parse_cron_spec(decoded, zones=zones)


def _require_aware_utc(value: object) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise CronValidationError("datetime.naive")
    return value.astimezone(timezone.utc)


def _resolve_local_occurrence(local_date: date, local_time: time, tz: ZoneInfo) -> datetime:
    """Resolve a local wall-clock (date, time) in ``tz`` to an exact UTC datetime.

    - Fall-back (fold): resolves exclusively to ``fold=0`` (first occurrence), so a
      repeated wall-clock hour never fires twice.
    - Spring-forward (gap): shifts to the first valid UTC instant at or after the
      transition where local wall-clock time reaches/exceeds the target time.
    """
    naive = datetime.combine(local_date, local_time)
    dt0 = naive.replace(tzinfo=tz, fold=0)
    u0 = dt0.astimezone(timezone.utc)
    if u0.astimezone(tz).replace(tzinfo=None) == naive:
        return u0

    # Spring-forward gap: u1 (fold=1) precedes the transition and u0 (fold=0) is
    # at or after it. Binary search integer seconds for the exact transition moment.
    dt1 = naive.replace(tzinfo=tz, fold=1)
    u1 = dt1.astimezone(timezone.utc)
    lo = int(u1.timestamp()) - 1
    hi = int(u0.timestamp()) + 1
    while lo < hi:
        mid = (lo + hi) // 2
        cand = datetime.fromtimestamp(mid, tz=timezone.utc)
        if cand.astimezone(tz).replace(tzinfo=None) >= naive:
            hi = mid
        else:
            lo = mid + 1
    return datetime.fromtimestamp(lo, tz=timezone.utc)


def _allowed_weekdays(rrule: str, anchor_utc: datetime, tz: ZoneInfo) -> frozenset[int] | None:
    if rrule == "FREQ=DAILY":
        return None
    if rrule == "FREQ=WEEKLY":
        return frozenset({anchor_utc.astimezone(tz).weekday()})
    prefix = "FREQ=WEEKLY;BYDAY="
    days = rrule[len(prefix):].split(",")
    return frozenset(_DAY_INDEX[day] for day in days)


def _next_fire_with_anchor(
    spec: CronSpec,
    after_utc: datetime,
    *,
    anchor_ref: datetime,
) -> datetime:
    tz = spec.zone
    after_norm = _require_aware_utc(after_utc)
    after_local = after_norm.astimezone(tz)
    target_time = spec.time_of_day
    allowed = _allowed_weekdays(spec.rrule, anchor_ref, tz)

    cand_date = after_local.date() - timedelta(days=1)
    for _ in range(16):
        if allowed is None or cand_date.weekday() in allowed:
            cand_utc = _resolve_local_occurrence(cand_date, target_time, tz)
            if cand_utc > after_norm:
                return cand_utc
        cand_date += timedelta(days=1)
    raise RuntimeError("unreachable: weekly recurrence must match within 16 days")


def _latest_fire_at_or_before(
    spec: CronSpec,
    now_utc: datetime,
    *,
    anchor_ref: datetime,
) -> datetime | None:
    tz = spec.zone
    now_local = now_utc.astimezone(tz)
    target_time = spec.time_of_day
    allowed = _allowed_weekdays(spec.rrule, anchor_ref, tz)

    cand_date = now_local.date() + timedelta(days=1)
    for _ in range(11):
        if allowed is None or cand_date.weekday() in allowed:
            cand_utc = _resolve_local_occurrence(cand_date, target_time, tz)
            if cand_utc <= now_utc:
                return cand_utc
        cand_date -= timedelta(days=1)
    return None


def next_fire_after(spec: CronSpec, after_utc: datetime) -> datetime:
    """Return the next UTC fire instant strictly after ``after_utc``.

    For ``FREQ=WEEKLY`` without ``BYDAY``, the target weekday is anchored to
    ``after_utc`` in ``spec.tzid``. Does not depend on ``spec.enabled`` so callers
    can preview schedules before enabling.
    """
    if not isinstance(spec, CronSpec):
        raise CronValidationError("spec.object")
    after_norm = _require_aware_utc(after_utc)
    return _next_fire_with_anchor(spec, after_norm, anchor_ref=after_norm)


def _normalize_trigger_token(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise CronValidationError("catch_up.source_invalid")
    normalized = value.strip().lower().replace("-", "_").replace(" ", "_")
    return normalized or None


def is_catch_up_blocked(*, source: str | None = None, reason: str | None = None) -> bool:
    """Return ``True`` when ``source`` or ``reason`` forbids catch-up (import/sync/profile_switch)."""
    norm_source = _normalize_trigger_token(source)
    norm_reason = _normalize_trigger_token(reason)
    return (
        norm_source in CATCH_UP_BLOCKED_SOURCES
        or norm_reason in CATCH_UP_BLOCKED_SOURCES
    )


def due_occurrences(
    spec: CronSpec,
    last_run_utc: datetime | None,
    now_utc: datetime,
    *,
    max_catch_up: int = DEFAULT_MAX_CATCH_UP,
    grace_seconds: int = DEFAULT_GRACE_SECONDS,
    catch_up_window_seconds: int | None = None,
    source: str | None = None,
    reason: str | None = None,
) -> list[datetime]:
    """Compute due UTC fire instants up to ``now_utc`` according to ``spec.catch_up``.

    - If ``spec.enabled`` is ``False``, always returns ``[]`` (off by default).
    - If ``source`` or ``reason`` is in ``CATCH_UP_BLOCKED_SOURCES`` (``import``,
      ``sync``, ``profile_switch``), catch-up is explicitly blocked and ``[]`` is
      returned.
    - If ``last_run_utc`` is ``None`` (no prior run baseline), only an occurrence
      falling inside the current grace window ``[now_utc - grace_seconds, now_utc]``
      is returned (no historical backfill without a prior anchor).
    - When ``last_run_utc`` is given:
      - ``catch_up == "none"``: returns ``[latest]`` only if the latest occurrence in
        ``(last_run_utc, now_utc]`` lies within ``[now_utc - grace_seconds, now_utc]``;
        otherwise returns ``[]``.
      - When ``catch_up_window_seconds`` (or ``spec.catch_up_window_seconds``) is set:
        allows catching up ONLY the latest missed window within
        ``[now_utc - catch_up_window_seconds, now_utc]`` (at most 1 occurrence).
      - ``catch_up == "latest"`` (unbounded legacy): returns ``[latest]`` for the most
        recent missed occurrence in ``(last_run_utc, now_utc]`` (at most 1), or ``[]``.
      - ``catch_up == "all"`` (unbounded legacy): returns chronological missed
        occurrences in ``(last_run_utc, now_utc]``, capped at ``max_catch_up``.
    """
    if not isinstance(spec, CronSpec):
        raise CronValidationError("spec.object")
    now = _require_aware_utc(now_utc)
    last_run = _require_aware_utc(last_run_utc) if last_run_utc is not None else None
    if type(max_catch_up) is not int or max_catch_up < 1:
        raise CronValidationError("catch_up.max_invalid")
    if type(grace_seconds) is not int or grace_seconds < 0:
        raise CronValidationError("catch_up.grace_invalid")

    effective_window = (
        catch_up_window_seconds
        if catch_up_window_seconds is not None
        else spec.catch_up_window_seconds
    )
    if effective_window is not None and (type(effective_window) is not int or effective_window < 0):
        raise CronValidationError("catch_up.window_invalid")

    if is_catch_up_blocked(source=source, reason=reason):
        return []

    if not spec.enabled:
        return []

    if last_run is None:
        window_start = now - timedelta(seconds=grace_seconds)
        latest = _latest_fire_at_or_before(spec, now, anchor_ref=now)
        if latest is not None and latest >= window_start:
            return [latest]
        return []

    if last_run >= now:
        return []

    if spec.catch_up == "none":
        window_start = now - timedelta(seconds=grace_seconds)
        latest = _latest_fire_at_or_before(spec, now, anchor_ref=last_run)
        if latest is not None and latest > last_run and latest >= window_start:
            return [latest]
        return []

    if effective_window is not None:
        window_start = now - timedelta(seconds=effective_window)
        latest = _latest_fire_at_or_before(spec, now, anchor_ref=last_run)
        if latest is not None and latest > last_run and latest >= window_start:
            return [latest]
        return []

    if spec.catch_up == "latest":
        latest = _latest_fire_at_or_before(spec, now, anchor_ref=last_run)
        if latest is not None and latest > last_run:
            return [latest]
        return []

    results: list[datetime] = []
    cursor = last_run
    while len(results) < max_catch_up:
        nxt = _next_fire_with_anchor(spec, cursor, anchor_ref=last_run)
        if nxt > now:
            break
        results.append(nxt)
        cursor = nxt
    return results
