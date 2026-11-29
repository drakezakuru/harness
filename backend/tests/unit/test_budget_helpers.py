"""Деньги и ревизии бюджета: точность, округление резерва вверх, границы, области лимитов."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from swarmdeck.services.budget import INT64_MAX, _as_decimal, _revision, _scopes
from swarmdeck.wire.errors import ErrorCode, SwarmError


def code_of(call):
    with pytest.raises(SwarmError) as error:
        call()
    return error.value.code


def test_money_is_parsed_exactly_and_a_lost_digit_is_an_error_unless_rounding_up_for_a_reservation():
    assert _as_decimal("12.5") == Decimal("12.5") and _as_decimal(Decimal("0.000000000001")) == Decimal("0.000000000001")  # 12 знаков — предел
    assert code_of(lambda: _as_decimal(Decimal("0.0000000000001"))) is ErrorCode.validation_error  # 13-й знак — потеря точности
    assert _as_decimal(Decimal("0.0000000000001"), round_up=True) == Decimal("0.000000000001")  # резерв округляется вверх, а не вниз
    assert _as_decimal(Decimal("1.0000000000011"), round_up=True) == Decimal("1.000000000002")


@pytest.mark.parametrize("bad", [True, 5, 1.5, None, "abc", "", "-1", "1e3", "NaN", Decimal("-1"), Decimal("NaN"), Decimal("Infinity")])
def test_non_money_values_are_refused(bad):
    assert code_of(lambda: _as_decimal(bad)) is ErrorCode.validation_error


def test_revisions_accept_ints_and_numeric_strings_in_range_and_missing_means_unknown_budget():
    assert _revision(0) == 0 and _revision(7) == 7 and _revision("12") == 12 and _revision(INT64_MAX) == INT64_MAX
    assert code_of(lambda: _revision(None)) is ErrorCode.budget_unknown
    assert code_of(lambda: _revision(True)) is ErrorCode.budget_unknown
    for bad in (-1, INT64_MAX + 1, "abc", "-1", ""):
        assert code_of(lambda bad=bad: _revision(bad)) is ErrorCode.validation_error, bad


def test_scopes_are_deduplicated_sorted_and_always_include_the_global_paid_limit_unless_told_otherwise():
    assert _scopes(["consumables", "consumables"]) == ("consumables", "paid_global")
    assert _scopes([], include_paid_global=False) == ()
    assert _scopes(["paid_global"], include_paid_global=False) == ("paid_global",)
    for bad in (["nope"], [5], [None]):
        assert code_of(lambda bad=bad: _scopes(bad)) is ErrorCode.validation_error


async def test_the_clock_uses_a_given_aware_time_and_refuses_a_naive_one():
    from swarmdeck.services.budget import _clock

    moment = datetime(2026, 10, 12, tzinfo=UTC)
    assert await _clock(None, moment) is moment  # сессия не нужна
    with pytest.raises(SwarmError):
        await _clock(None, datetime(2026, 10, 12))
