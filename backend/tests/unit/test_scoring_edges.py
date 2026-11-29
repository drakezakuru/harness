"""FIND-06 (границы): пороги баллов, округление half-up, границы срока, стек множителей, негативные ветки."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from swarmdeck.services.scoring import _round_half_up, _value_usd, score
from swarmdeck.wire.c10_findings import OfferTerms
from swarmdeck.wire.types import format_time

NOW = datetime(2026, 10, 9, 12, 0, tzinfo=UTC)


def terms(*, card="none", amounts=None, expires_at=None, geo_deny=None) -> OfferTerms:
    return OfferTerms.model_validate({
        "service_id": "acme", "service_name": "Acme", "canonical_url": "https://acme.example/free", "offer_kind": "llm",
        "description": "x", "card_requirement": card, "expires_at": expires_at, "geo_deny": geo_deny,
        "amounts": [{"amount": "80", "unit": "usd", "period": "once"}] if amounts is None else amounts,
    })


def test_both_unknown_give_nulls_and_empty_reasons():
    result = score(terms(card="unknown", amounts=[]), verified=True, now=NOW)
    assert result.effort_score is None and result.worth_score is None
    assert result.unknown_inputs == ["card_requirement", "value_usd"]  # порядок: сначала карта, потом сумма
    assert result.reasons == [] and result.scoring_revision == "1"


def test_unknown_card_still_scores_a_known_value():
    """Неизвестная карта не должна стирать оценку: 42 из 47 находок оставались без worth_score,
    хотя сумма была известна, и лента не могла отсортировать их по ценности."""
    result = score(terms(card="unknown"), verified=True, now=NOW)  # $80, карта не выяснена
    assert result.effort_score is None  # усилие остаётся честно неизвестным
    assert result.worth_score is not None and result.worth_score > 0
    assert result.unknown_inputs == ["card_requirement"]
    assert any("усилие неизвестно" in reason for reason in result.reasons)  # допущение названо, а не скрыто


def test_unknown_value_keeps_only_effort_reason():
    result = score(terms(card="debit", amounts=[]), verified=False, now=NOW)
    assert result.effort_score == 3 and result.worth_score is None
    assert result.unknown_inputs == ["value_usd"]
    assert len(result.reasons) == 1 and result.reasons[0].startswith("Усилие 3")
    assert not any("×0.6" in r for r in result.reasons)  # без суммы множитель «не подтверждено» не применяется


def test_usd_amount_null_is_not_a_value():
    null_usd = score(terms(amounts=[{"amount": None, "unit": "usd", "period": "once"}]), verified=True, now=NOW)
    assert null_usd.worth_score is None and null_usd.unknown_inputs == ["value_usd"]
    mixed = terms(amounts=[{"amount": None, "unit": "usd"}, {"amount": "5", "unit": "usd", "period": "once"}])
    assert score(mixed, verified=True, now=NOW).worth_score == 4  # $5 → 3 балла + бонус; null-сумма пропущена


def test_non_usd_units_are_ignored():
    amounts = [
        {"amount": "1000000", "unit": "tokens", "period": "once"},
        {"amount": "5000", "unit": "requests", "period": "month"},
        {"amount": "100", "unit": "credits", "unit_label": "cr", "period": "once"},
        {"amount": "7", "unit": "other", "unit_label": "gb", "period": "once"},
    ]
    result = score(terms(amounts=amounts), verified=True, now=NOW)
    assert result.effort_score == 1 and result.worth_score is None
    assert result.unknown_inputs == ["value_usd"]


def test_missing_period_is_not_once_and_gets_note():
    result = score(terms(amounts=[{"amount": "80", "unit": "usd"}]), verified=True, now=NOW)  # period → unknown
    assert result.worth_score == 9  # сумма та же, что и разовая, но период не доказан
    assert any("«unknown»" in r for r in result.reasons)
    once = score(terms(), verified=True, now=NOW)
    assert not any("не разовая" in r for r in once.reasons)  # у разовой суммы пометки нет


def test_largest_periodic_wins_without_once():
    amounts = [{"amount": "500", "unit": "usd", "period": "month"}, {"amount": "10000", "unit": "usd", "period": "year"}]
    result = score(terms(amounts=amounts), verified=True, now=NOW)
    assert result.worth_score == 10  # $10000 → 10 баллов
    assert any("«year»" in r for r in result.reasons)


def test_tiny_once_beats_huge_periodic():
    amounts = [{"amount": "1", "unit": "usd", "period": "once"}, {"amount": "10000", "unit": "usd", "period": "month"}]
    assert score(terms(amounts=amounts), verified=True, now=NOW).worth_score == 2  # $1 → 1 балл + бонус


def test_multiple_once_take_max():
    amounts = [{"amount": "10", "unit": "usd", "period": "once"}, {"amount": "200", "unit": "usd", "period": "once"}]
    result = score(terms(card="debit", amounts=amounts), verified=True, now=NOW)
    assert result.worth_score == 3  # 9 баллов / усилие 3
    assert "Ценность: $200 → 9 баллов, делим на усилие 3" in result.reasons


def test_zero_amount_gives_zero_points_not_null():
    result = score(terms(card="credit", amounts=[{"amount": "0", "unit": "usd", "period": "once"}]), verified=True, now=NOW)
    assert result.worth_score == 0 and result.unknown_inputs == []  # 0 — оценка, а не «неизвестно»
    no_card = score(terms(amounts=[{"amount": "0", "unit": "usd", "period": "once"}]), verified=True, now=NOW)
    assert no_card.worth_score == 1  # только бонус «без карты»


def test_fractional_point_threshold():
    low = terms(amounts=[{"amount": "0.33", "unit": "usd", "period": "once"}])
    high = terms(amounts=[{"amount": "0.34", "unit": "usd", "period": "once"}])
    assert score(low, verified=True, now=NOW).worth_score == 1  # 0 баллов + бонус
    assert score(high, verified=True, now=NOW).worth_score == 2  # 1 балл + бонус


def test_ten_points_threshold():
    just_below = terms(card="vcc", amounts=[{"amount": "236", "unit": "usd", "period": "once"}])
    just_above = terms(card="vcc", amounts=[{"amount": "237", "unit": "usd", "period": "once"}])
    assert score(just_below, verified=True, now=NOW).worth_score == 2  # 9 баллов / 4 = 2.25 → 2
    assert score(just_above, verified=True, now=NOW).worth_score == 3  # 10 баллов / 4 = 2.5 → 3 (half-up)


def test_points_and_worth_are_capped_at_ten():
    result = score(terms(amounts=[{"amount": "1000", "unit": "usd", "period": "once"}]), verified=True, now=NOW)
    assert result.worth_score == 10  # 12 баллов обрезаны до 10, 10 + бонус 1 обрезан до 10
    assert any("→ 10 баллов" in r for r in result.reasons)


def test_half_up_rounding_is_not_bankers():
    vcc_two = terms(card="vcc", amounts=[{"amount": "2", "unit": "usd", "period": "once"}])
    assert score(vcc_two, verified=True, now=NOW).worth_score == 1  # ровно 0.5 → вверх до 1
    assert score(vcc_two, verified=False, now=NOW).worth_score == 0  # 0.5×0.6=0.3 → 0: ноль без карты-«none»


def test_expired_with_card_is_zero_not_null():
    past = format_time(NOW - timedelta(seconds=1))
    result = score(terms(card="debit", expires_at=past), verified=True, now=NOW)
    assert result.worth_score == 0 and result.unknown_inputs == []
    assert "Срок истёк: 0" in result.reasons
    at_now = score(terms(card="debit", expires_at=format_time(NOW)), verified=True, now=NOW)
    assert at_now.worth_score == 0  # граница включительна: ровно сейчас — уже истёк


def test_expired_overrides_unverified_but_keeps_no_card_bonus():
    past = format_time(NOW - timedelta(days=1))
    result = score(terms(expires_at=past), verified=False, now=NOW)
    assert result.worth_score == 1  # 0 после истечения + бонус «без карты»
    assert "Не подтверждено доказательством: ×0.6" in result.reasons
    assert "Срок истёк: 0" in result.reasons and "Без карты: +1" in result.reasons
    assert not any(r.startswith("Живёт") for r in result.reasons)  # истёк ≠ короткий срок


def test_short_life_boundary_is_exactly_seven_days():
    exact = format_time(NOW + timedelta(days=7))
    result = score(terms(expires_at=exact), verified=True, now=NOW)
    assert result.worth_score == 9  # ровно 7 дней — ещё не «меньше 7 дней»
    assert not any(r.startswith("Живёт") for r in result.reasons)
    under = format_time(NOW + timedelta(days=7) - timedelta(microseconds=1))
    assert score(terms(expires_at=under), verified=True, now=NOW).worth_score == 5  # 8×0.5 + бонус


def test_unverified_and_short_life_stack_in_order():
    soon = format_time(NOW + timedelta(days=3))
    result = score(terms(expires_at=soon), verified=False, now=NOW)
    assert result.worth_score == 3  # 8×0.6×0.5 = 2.4 → 2, + бонус
    order = ["Усилие", "Ценность", "Не подтверждено", "Живёт", "Без карты"]
    idx = [next(i for i, r in enumerate(result.reasons) if r.startswith(prefix)) for prefix in order]
    assert idx == sorted(idx)  # причины идут в порядке применения множителей


def test_geo_restriction_does_not_change_score():
    baseline = score(terms(), verified=True, now=NOW)
    denied = score(terms(geo_deny=["US"]), verified=True, now=NOW)
    assert (denied.effort_score, denied.worth_score) == (baseline.effort_score, baseline.worth_score) == (1, 9)
    assert denied.unknown_inputs == []


def test_naive_now_raises_only_when_expiry_set():
    naive = datetime(2026, 10, 9, 12, 0)  # без срока `now` не используется
    assert score(terms(), verified=True, now=naive).worth_score == 9
    with pytest.raises(TypeError):  # aware expires_at − naive now
        score(terms(expires_at=format_time(NOW + timedelta(days=30))), verified=True, now=naive)


@pytest.mark.parametrize(("value", "expected"), [(0.0, 0), (0.49, 0), (0.5, 1), (2.5, 3), (9.5, 10), (10.4, 10)])
def test_round_half_up(value, expected):
    assert _round_half_up(value) == expected


def test_value_usd_selection():
    assert _value_usd(terms(amounts=[])) == (None, None)
    assert _value_usd(terms(amounts=[{"amount": None, "unit": "usd", "period": "once"}])) == (None, None)
    assert _value_usd(terms(amounts=[{"amount": "10", "unit": "tokens", "period": "once"}])) == (None, None)
    assert _value_usd(terms(amounts=[{"amount": "10", "unit": "usd", "period": "once"}])) == (Decimal("10"), None)
    monthly = terms(amounts=[{"amount": "10", "unit": "usd", "period": "month"}])
    assert _value_usd(monthly) == (Decimal("10"), "сумма за период «month», не разовая")
