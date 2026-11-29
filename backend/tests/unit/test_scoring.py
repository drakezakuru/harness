"""FIND-06: оценка усилия/ценности — объяснимая, без выдумок, без складывания разных периодов."""

from datetime import UTC, datetime, timedelta

from swarmdeck.services.scoring import score
from swarmdeck.wire.c10_findings import OfferTerms
from swarmdeck.wire.types import format_time

NOW = datetime(2026, 10, 9, 12, 0, tzinfo=UTC)


def terms(*, card="none", amounts=None, expires_at=None) -> OfferTerms:
    return OfferTerms.model_validate({
        "service_id": "acme", "service_name": "Acme", "canonical_url": "https://acme.example/free", "offer_kind": "llm",
        "description": "x", "card_requirement": card, "expires_at": expires_at,
        "amounts": [{"amount": "80", "unit": "usd", "period": "once"}] if amounts is None else amounts,
    })


def test_no_card_verified_is_hot():
    result = score(terms(), verified=True, now=NOW)
    assert (result.effort_score, result.worth_score) == (1, 9)  # 8 баллов / 1 + бонус «без карты»
    assert result.unknown_inputs == [] and result.reasons


def test_unverified_scales_down_and_card_raises_effort():
    assert score(terms(), verified=False, now=NOW).worth_score == 6  # 8*0.6=4.8 +1
    credit = score(terms(card="credit"), verified=True, now=NOW)
    assert (credit.effort_score, credit.worth_score) == (3, 3)
    assert score(terms(card="vcc"), verified=True, now=NOW).effort_score == 4


def test_unknown_inputs_give_null_not_a_guess():
    # Неизвестная карта: усилие честно не выдумывается (None), но ценность при известной сумме
    # считается с названным допущением — иначе 42 из 47 находок оставались без worth_score.
    unknown_card = score(terms(card="unknown"), verified=True, now=NOW)
    assert unknown_card.effort_score is None and unknown_card.worth_score == 3
    assert unknown_card.unknown_inputs == ["card_requirement"]
    tokens_only = score(terms(amounts=[{"amount": "1000000", "unit": "tokens"}]), verified=True, now=NOW)
    assert tokens_only.effort_score == 1 and tokens_only.worth_score is None
    assert tokens_only.unknown_inputs == ["value_usd"]
    assert score(terms(amounts=[]), verified=True, now=NOW).worth_score is None


def test_expiry_and_periods():
    soon = format_time(NOW + timedelta(days=3))
    assert score(terms(expires_at=soon), verified=True, now=NOW).worth_score == 5  # 8*0.5 +1
    past = format_time(NOW - timedelta(days=1))
    assert score(terms(expires_at=past), verified=True, now=NOW).worth_score == 1  # 0 + бонус
    monthly = score(terms(amounts=[{"amount": "80", "unit": "usd", "period": "month"}]), verified=True, now=NOW)
    assert any("период" in r for r in monthly.reasons)
    mixed = terms(amounts=[{"amount": "500", "unit": "usd", "period": "month"}, {"amount": "10", "unit": "usd", "period": "once"}])
    assert score(mixed, verified=True, now=NOW).worth_score == 5  # берётся разовая $10 (4 балла) + бонус, а не $500 за месяц
