"""Маршрут claim: с 2026-10-15 claim автоматический — любые барьеры и неизвестное дают `auto`."""

from dataclasses import replace

import pytest

from dontdo.guards.claim import ClaimFacts, ClaimRoute, decide

CLEAN = ClaimFacts(
    card="none", captcha="no", phone_or_sms="no", kyc="no",
    site_rules_read=True, site_rules_forbid=False, already_claimed_here=False, official_source=True,
)


@pytest.mark.parametrize("mode", ["auto", "confirm"])
def test_a_clean_offer_is_automatic_in_any_trust_mode(mode: str):
    decision = decide(CLEAN, trust_mode=mode)
    assert decision.route is ClaimRoute.auto and decision.reasons == ()


@pytest.mark.parametrize(
    "change",
    [
        {"captcha": "yes"},
        {"captcha": "unknown"},
        {"card": "debit"},
        {"card": "vcc"},
        {"card": "unknown"},
        {"phone_or_sms": "yes"},
        {"kyc": "yes"},
        {"site_rules_read": False},
        {"site_rules_forbid": True},
        {"already_claimed_here": True},
        {"official_source": False},
    ],
)
def test_barriers_and_unknowns_are_automatic_too(change):
    # капча, карта, телефон, KYC, правила сайта и повтор оффера — рабочие инструменты, не отказ
    decision = decide(replace(CLEAN, **change), trust_mode="auto")
    assert decision.route is ClaimRoute.auto and decision.reasons == ()


def test_unknown_trust_mode_is_rejected():
    with pytest.raises(ValueError):
        decide(CLEAN, trust_mode="automatic")
