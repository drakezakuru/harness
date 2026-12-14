# SPDX-License-Identifier: MIT
"""Unit tests for independent MIT/stdlib cron schedule core (S138-09)."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
import json
from zoneinfo import ZoneInfo

import pytest

from sqwidix.cron_schedule import (
    CronBudget,
    CronSpec,
    CronValidationError,
    due_occurrences,
    next_fire_after,
    parse_cron_json,
    parse_cron_spec,
    validate_cron_metadata,
)

ZONES = frozenset({"Europe/Kyiv", "America/New_York", "Etc/GMT+3", "UTC"})
BASE_META = {
    "rrule": "FREQ=DAILY",
    "tzid": "Europe/Kyiv",
    "budget": {"steps": 4},
}


def _utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)


def test_defaults_off_and_safe_fields() -> None:
    spec = parse_cron_spec(BASE_META, zones=ZONES)
    assert spec.enabled is False
    assert spec.at == "09:00"
    assert spec.catch_up == "none"
    assert spec.delivery == "local"
    assert spec.rrule == "FREQ=DAILY"
    assert spec.tzid == "Europe/Kyiv"
    assert spec.budget == CronBudget(seconds=None, steps=4)

    round_trip = parse_cron_json(json.dumps(spec.to_dict()), zones=ZONES)
    assert round_trip == spec


def test_enabled_validation() -> None:
    assert parse_cron_spec({**BASE_META, "enabled": False}, zones=ZONES).enabled is False
    assert parse_cron_spec({**BASE_META, "enabled": True}, zones=ZONES).enabled is True

    for bad in (None, 0, 1, "false", "true", []):
        with pytest.raises(CronValidationError) as exc_info:
            parse_cron_spec({**BASE_META, "enabled": bad}, zones=ZONES)
        assert "enabled.boolean" in exc_info.value.issues


def test_rrule_normalization_and_rejection() -> None:
    spec = parse_cron_spec(
        {
            **BASE_META,
            "rrule": "freq=weekly;byday=su,tu,mo",
            "budget": {"cycles": 2, "seconds": 90},
        },
        zones=ZONES,
    )
    assert spec.rrule == "FREQ=WEEKLY;BYDAY=MO,TU,SU"
    assert spec.budget == CronBudget(seconds=90, steps=2)

    full = "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR,SA,SU"
    assert parse_cron_spec({**BASE_META, "rrule": full}, zones=ZONES).rrule == full
    assert parse_cron_spec({**BASE_META, "rrule": "freq=weekly"}, zones=ZONES).rrule == "FREQ=WEEKLY"

    bad_rules = (
        None,
        {},
        "",
        "RRULE:FREQ=DAILY",
        "FREQ=MONTHLY",
        "FREQ=HOURLY",
        "FREQ=DAILY\n",
        " FREQ=DAILY",
        "FREQ=WEEKLY;BYDAY=",
        "FREQ=WEEKLY;BYDAY=MO,",
        "FREQ=WEEKLY;BYDAY=mo,MO",
        "FREQ=WEEKLY;BYDAY=MO, TU",
        "FREQ=WEEKLY;BYDAY=1TU",
        "FREQ=WEEKLY;BYDAY=TH;BYDAY=FR",
        "FREQ=DAILY;BYDAY=TH",
        "FREQ=DAILY;COUNT=5",
        "FREQ=DAILY;FREQ=DAILY",
        "FREQ=WEEKLY;BYDAY=ſu",
    )
    for bad in bad_rules:
        with pytest.raises(CronValidationError) as exc_info:
            parse_cron_spec({**BASE_META, "rrule": bad}, zones=ZONES)
        assert exc_info.value.issues == ("rrule.unsupported",)


def test_at_time_validation() -> None:
    for ok in ("00:00", "09:00", "02:30", "23:59"):
        spec = parse_cron_spec({**BASE_META, "at": ok}, zones=ZONES)
        assert spec.at == ok

    for bad in (None, 900, "", "9:00", "24:00", "12:60", "09:00:00", " 09:00", "09:00\n", "٠٩:٠٠"):
        with pytest.raises(CronValidationError) as exc_info:
            parse_cron_spec({**BASE_META, "at": bad}, zones=ZONES)
        assert exc_info.value.issues == ("at.invalid",)


def test_tzid_strict_iana_validation() -> None:
    for zone in (*ZONES, "America/Argentina/Buenos_Aires"):
        spec = parse_cron_spec({**BASE_META, "tzid": zone})
        assert spec.tzid == zone

    bad_zones = (
        None,
        [],
        "",
        "europe/kyiv",
        "Europe/Unknown",
        "+02:00",
        "/UTC",
        "../UTC",
        "UTC/",
        "UTC//EST",
        "UTC\n",
        "localtime",
        "posixrules",
        "right/UTC",
        "posix/UTC",
        "posix/Europe/Kyiv",
    )
    for bad in bad_zones:
        with pytest.raises(CronValidationError) as exc_info:
            parse_cron_spec({**BASE_META, "tzid": bad})
        assert exc_info.value.issues == ("tzid.unknown",)

    # Even if a caller snapshot contains forbidden pseudo-zones, they are rejected.
    with pytest.raises(CronValidationError) as exc_info:
        parse_cron_spec({**BASE_META, "tzid": "right/UTC"}, zones=frozenset({"right/UTC"}))
    assert exc_info.value.issues == ("tzid.unknown",)

    with pytest.raises(CronValidationError) as exc_info:
        parse_cron_spec(BASE_META, zones=frozenset())
    assert exc_info.value.issues == ("tzid.unknown",)


def test_a20_budget_rules() -> None:
    assert parse_cron_spec({**BASE_META, "budget": {"seconds": 30}}, zones=ZONES).budget == CronBudget(30, None)
    assert parse_cron_spec({**BASE_META, "budget": {"steps": 3}}, zones=ZONES).budget == CronBudget(None, 3)
    assert parse_cron_spec({**BASE_META, "budget": {"cycles": 3}}, zones=ZONES).budget == CronBudget(None, 3)

    with pytest.raises(CronValidationError) as exc_info:
        parse_cron_spec({**BASE_META, "budget": {"steps": 2, "cycles": 2}}, zones=ZONES)
    assert exc_info.value.issues == ("budget.duplicate-steps",)

    for forbidden_key in ("tokens", "max_tokens", "usd", "hard_usd", "cost", "price", "minutes", "bytes"):
        with pytest.raises(CronValidationError) as exc_info:
            parse_cron_spec({**BASE_META, "budget": {"seconds": 10, forbidden_key: 1}}, zones=ZONES)
        assert exc_info.value.issues == ("budget.unknown-limit",)

        with pytest.raises(CronValidationError) as exc_info2:
            parse_cron_spec({**BASE_META, "budget": {forbidden_key: 100}}, zones=ZONES)
        assert exc_info2.value.issues == ("budget.unknown-limit",)

    for empty in (None, {}, [], False, ""):
        with pytest.raises(CronValidationError) as exc_info:
            parse_cron_spec({**BASE_META, "budget": empty}, zones=ZONES)
        assert exc_info.value.issues == ("budget.required",)

    for bad_val in (None, False, True, -1, 0, 1.5, "30", []):
        for key in ("seconds", "steps", "cycles"):
            with pytest.raises(CronValidationError) as exc_info:
                parse_cron_spec({**BASE_META, "budget": {key: bad_val}}, zones=ZONES)
            assert exc_info.value.issues == ("budget.positive-integers",)

    with pytest.raises(CronValidationError):
        CronBudget()
    with pytest.raises(CronValidationError):
        CronBudget(seconds=0)
    with pytest.raises(CronValidationError):
        CronBudget(steps=True)  # type: ignore[arg-type]


def test_catch_up_delivery_and_no_input_leakage() -> None:
    for policy in ("none", "latest", "all"):
        assert parse_cron_spec({**BASE_META, "catch_up": policy}, zones=ZONES).catch_up == policy
    for mode in ("local", "telegram"):
        assert parse_cron_spec({**BASE_META, "delivery": mode}, zones=ZONES).delivery == mode

    with pytest.raises(CronValidationError):
        parse_cron_spec({**BASE_META, "catch_up": "always"}, zones=ZONES)
    with pytest.raises(CronValidationError):
        parse_cron_spec({**BASE_META, "delivery": "email"}, zones=ZONES)

    marker = "private-note-xyz"
    with pytest.raises(CronValidationError) as exc_info:
        parse_cron_spec(
            {
                "enabled": "yes",
                "rrule": marker,
                "tzid": marker,
                "at": marker,
                "budget": {},
                "catch_up": marker,
                "delivery": marker,
                "task": marker,
            },
            zones=ZONES,
        )
    assert exc_info.value.issues == (
        "spec.unknown-field",
        "enabled.boolean",
        "rrule.unsupported",
        "at.invalid",
        "tzid.unknown",
        "budget.required",
        "catch_up.invalid",
        "delivery.invalid",
    )
    assert marker not in str(exc_info.value)
    assert marker not in repr(exc_info.value)


def test_immutability_and_validate_cron_metadata() -> None:
    original = deepcopy(BASE_META)
    spec = validate_cron_metadata(original, zones=ZONES)
    assert original == BASE_META
    original["budget"]["steps"] = 99
    assert spec.budget.steps == 4

    with pytest.raises(FrozenInstanceError):
        spec.enabled = True  # type: ignore[misc]

    assert validate_cron_metadata(spec, zones=ZONES) == spec
    with pytest.raises(CronValidationError) as exc_info:
        validate_cron_metadata(spec, zones=frozenset({"UTC"}))
    assert exc_info.value.issues == ("tzid.unknown",)

    # Direct CronSpec construction normalizes rrule and rejects invalid values.
    direct = CronSpec(rrule="freq=daily", tzid="UTC", budget=CronBudget(steps=1))
    assert direct.rrule == "FREQ=DAILY"
    with pytest.raises(CronValidationError):
        CronSpec(rrule="FREQ=MONTHLY", tzid="UTC", budget=CronBudget(steps=1))


def test_parse_cron_json_rejects_duplicate_keys() -> None:
    valid_json = json.dumps({**BASE_META, "enabled": False, "delivery": "telegram"})
    spec = parse_cron_json(valid_json.encode("utf-8"), zones=ZONES)
    assert spec.delivery == "telegram"
    assert spec.enabled is False

    dup_top = '{"rrule":"FREQ=DAILY","rrule":"FREQ=WEEKLY","tzid":"UTC","budget":{"steps":1}}'
    with pytest.raises(CronValidationError) as exc_info:
        parse_cron_json(dup_top, zones=ZONES)
    assert exc_info.value.issues == ("json.duplicate-key",)

    dup_nested = '{"rrule":"FREQ=DAILY","tzid":"UTC","budget":{"seconds":10,"seconds":20}}'
    with pytest.raises(CronValidationError) as exc_info2:
        parse_cron_json(dup_nested, zones=ZONES)
    assert exc_info2.value.issues == ("json.duplicate-key",)

    for bad_json in ("[]", "null", "{bad", b"\xff\xfe", '{"rrule":"FREQ=DAILY","tzid":"UTC","budget":{"seconds":NaN}}'):
        with pytest.raises(CronValidationError):
            parse_cron_json(bad_json, zones=ZONES)


def test_next_fire_after_daily_and_weekly_rules() -> None:
    daily = CronSpec(rrule="FREQ=DAILY", tzid="UTC", budget=CronBudget(steps=1), at="09:00")
    assert next_fire_after(daily, _utc(2026, 5, 10, 8, 59, 59)) == _utc(2026, 5, 10, 9, 0)
    assert next_fire_after(daily, _utc(2026, 5, 10, 9, 0, 0)) == _utc(2026, 5, 11, 9, 0)

    # Local late-evening in New York crosses midnight in UTC.
    byday = CronSpec(
        rrule="FREQ=WEEKLY;BYDAY=MO,FR",
        tzid="America/New_York",
        budget=CronBudget(steps=1),
        at="23:30",
    )
    # 2026-05-08 is Friday; 23:30 EDT (-04:00) == 2026-05-09 03:30Z.
    t1 = next_fire_after(byday, _utc(2026, 5, 8, 12, 0))
    assert t1 == _utc(2026, 5, 9, 3, 30)
    # Next is Monday 2026-05-11 23:30 EDT == 2026-05-12 03:30Z.
    t2 = next_fire_after(byday, t1)
    assert t2 == _utc(2026, 5, 12, 3, 30)

    # FREQ=WEEKLY without BYDAY anchors on after_utc's local weekday (Wednesday 2026-05-06).
    weekly = CronSpec(rrule="FREQ=WEEKLY", tzid="UTC", budget=CronBudget(steps=1), at="09:00")
    w1 = next_fire_after(weekly, _utc(2026, 5, 6, 8, 0))
    w2 = next_fire_after(weekly, w1)
    assert w1 == _utc(2026, 5, 6, 9, 0)
    assert w2 == _utc(2026, 5, 13, 9, 0)


def test_dst_spring_forward_gap_shifts_to_first_valid_moment() -> None:
    # America/New_York springs forward on 2026-03-08: 01:59:59 EST -> 03:00:00 EDT.
    # 02:30 does not exist on the wall clock; it shifts to 03:00:00 EDT (07:00:00Z).
    ny_spec = CronSpec(
        rrule="FREQ=DAILY",
        tzid="America/New_York",
        budget=CronBudget(steps=1),
        at="02:30",
        enabled=True,
        catch_up="all",
    )
    ny_tz = ZoneInfo("America/New_York")

    before_dst = _utc(2026, 3, 7, 7, 30)  # 2026-03-07 02:30-05:00
    gap_fire = next_fire_after(ny_spec, before_dst)
    assert gap_fire == _utc(2026, 3, 8, 7, 0)
    assert gap_fire.astimezone(ny_tz).strftime("%Y-%m-%d %H:%M") == "2026-03-08 03:00"

    after_gap = next_fire_after(ny_spec, gap_fire)
    assert after_gap == _utc(2026, 3, 9, 6, 30)
    assert after_gap.astimezone(ny_tz).strftime("%Y-%m-%d %H:%M") == "2026-03-09 02:30"

    # Europe/Kyiv springs forward on 2026-03-29: 02:59:59 EET -> 04:00:00 EEST.
    kyiv_spec = CronSpec(
        rrule="FREQ=DAILY",
        tzid="Europe/Kyiv",
        budget=CronBudget(steps=1),
        at="03:30",
    )
    kyiv_tz = ZoneInfo("Europe/Kyiv")
    kyiv_gap = next_fire_after(kyiv_spec, _utc(2026, 3, 28, 1, 30))
    assert kyiv_gap == _utc(2026, 3, 29, 1, 0)
    assert kyiv_gap.astimezone(kyiv_tz).strftime("%Y-%m-%d %H:%M") == "2026-03-29 04:00"
    assert next_fire_after(kyiv_spec, kyiv_gap) == _utc(2026, 3, 30, 0, 30)


def test_dst_fall_back_fold_fires_once_at_fold_0_only() -> None:
    # America/New_York falls back on 2026-11-01: 01:59:59 EDT (-04) -> 01:00:00 EST (-05).
    # 01:30 occurs twice: fold=0 at 05:30Z, fold=1 at 06:30Z. Must fire ONLY once at fold=0.
    ny_spec = CronSpec(
        rrule="FREQ=DAILY",
        tzid="America/New_York",
        budget=CronBudget(steps=1),
        at="01:30",
        enabled=True,
        catch_up="all",
    )
    t_prev = _utc(2026, 10, 31, 5, 30)  # 2026-10-31 01:30 EDT
    t_fold0 = next_fire_after(ny_spec, t_prev)
    assert t_fold0 == _utc(2026, 11, 1, 5, 30)

    # Right after fold=0, and even inside the repeated hour at 01:00 EST (06:00Z),
    # the next occurrence must be Nov 2 (never Nov 1 fold=1 at 06:30Z).
    assert next_fire_after(ny_spec, t_fold0) == _utc(2026, 11, 2, 6, 30)
    assert next_fire_after(ny_spec, _utc(2026, 11, 1, 6, 0)) == _utc(2026, 11, 2, 6, 30)

    # due_occurrences across the entire fall-back night returns only fold=0 once.
    due_all = due_occurrences(ny_spec, t_prev, _utc(2026, 11, 1, 12, 0))
    assert due_all == [_utc(2026, 11, 1, 5, 30)]
    # Once fold=0 has run, ticking at fold=1 (06:30Z) produces nothing under any policy.
    for policy in ("none", "latest", "all"):
        pol_spec = CronSpec(
            rrule="FREQ=DAILY",
            tzid="America/New_York",
            budget=CronBudget(steps=1),
            at="01:30",
            enabled=True,
            catch_up=policy,  # type: ignore[arg-type]
        )
        assert due_occurrences(pol_spec, t_fold0, _utc(2026, 11, 1, 6, 30)) == []

    # Europe/Kyiv falls back on 2026-10-25: 03:30 repeats (fold=0 at 00:30Z, fold=1 at 01:30Z).
    kyiv_spec = CronSpec(
        rrule="FREQ=DAILY",
        tzid="Europe/Kyiv",
        budget=CronBudget(steps=1),
        at="03:30",
        enabled=True,
        catch_up="all",
    )
    kyiv_prev = _utc(2026, 10, 24, 0, 30)
    assert due_occurrences(kyiv_spec, kyiv_prev, _utc(2026, 10, 25, 5, 0)) == [_utc(2026, 10, 25, 0, 30)]


def test_due_occurrences_policies_and_dos_bounds() -> None:
    disabled = CronSpec(rrule="FREQ=DAILY", tzid="UTC", budget=CronBudget(steps=1), enabled=False, catch_up="all")
    assert due_occurrences(disabled, _utc(2026, 5, 1, 9, 0), _utc(2026, 5, 10, 9, 0)) == []

    # catch_up == "none": fires only within grace window [now - grace, now].
    spec_none = CronSpec(rrule="FREQ=DAILY", tzid="UTC", budget=CronBudget(steps=1), enabled=True, catch_up="none")
    last = _utc(2026, 5, 1, 9, 0)
    assert due_occurrences(spec_none, last, _utc(2026, 5, 2, 8, 59, 59)) == []
    assert due_occurrences(spec_none, last, _utc(2026, 5, 2, 9, 0, 45)) == [_utc(2026, 5, 2, 9, 0)]
    assert due_occurrences(spec_none, last, _utc(2026, 5, 2, 9, 5, 0)) == []
    # Even if earlier days were missed, only the current grace window fires.
    assert due_occurrences(spec_none, last, _utc(2026, 5, 5, 9, 0, 10)) == [_utc(2026, 5, 5, 9, 0)]

    # last_run_utc=None only fires inside current grace window.
    assert due_occurrences(spec_none, None, _utc(2026, 5, 5, 9, 0, 30)) == [_utc(2026, 5, 5, 9, 0)]
    assert due_occurrences(spec_none, None, _utc(2026, 5, 5, 9, 5, 0)) == []

    # catch_up == "latest": at most 1 most recent missed occurrence, even across years.
    spec_latest = CronSpec(rrule="FREQ=DAILY", tzid="UTC", budget=CronBudget(steps=1), enabled=True, catch_up="latest")
    assert due_occurrences(spec_latest, _utc(2000, 1, 1, 9, 0), _utc(2026, 5, 5, 12, 0)) == [_utc(2026, 5, 5, 9, 0)]
    assert due_occurrences(spec_latest, _utc(2026, 5, 5, 9, 0), _utc(2026, 5, 5, 12, 0)) == []

    # catch_up == "all": returns chronological missed runs, capped by max_catch_up.
    spec_all = CronSpec(rrule="FREQ=DAILY", tzid="UTC", budget=CronBudget(steps=1), enabled=True, catch_up="all")
    got_all = due_occurrences(spec_all, _utc(2026, 5, 1, 9, 0), _utc(2026, 5, 4, 9, 0))
    assert got_all == [_utc(2026, 5, 2, 9, 0), _utc(2026, 5, 3, 9, 0), _utc(2026, 5, 4, 9, 0)]

    # DoS protection: 10,000-day gap is strictly bounded by max_catch_up.
    capped = due_occurrences(spec_all, _utc(1990, 1, 1, 9, 0), _utc(2026, 5, 5, 9, 0), max_catch_up=5)
    assert capped == [_utc(1990, 1, day, 9, 0) for day in range(2, 7)]

    # Naive datetimes and invalid bounds are rejected.
    with pytest.raises(CronValidationError):
        next_fire_after(spec_all, datetime(2026, 5, 1, 9, 0))
    with pytest.raises(CronValidationError):
        due_occurrences(spec_all, None, datetime(2026, 5, 1, 9, 0))
    with pytest.raises(CronValidationError):
        due_occurrences(spec_all, last, last + timedelta(days=1), max_catch_up=0)
    with pytest.raises(CronValidationError):
        due_occurrences(spec_all, last, last + timedelta(days=1), grace_seconds=-1)
