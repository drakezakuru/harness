"""C10: нормализация условий, материальный отпечаток и сравнение «то же / дополнено / изменено / неясно» (без БД)."""

import pytest
from pydantic import ValidationError

from swarmdeck.services.findings import (
    canonical_url,
    compare_terms,
    material_digest,
    material_projection,
    normalize_terms,
)
from swarmdeck.wire.c10_findings import Amount, FindingDraft, OfferTerms

PROFILE = "00000000-0000-4000-8000-000000000001"


def terms(**kw) -> OfferTerms:
    values = {
        "service_id": "acme", "service_name": "Acme", "canonical_url": "https://acme.example/free", "offer_kind": "llm",
        "description": "бесплатные кредиты", "amounts": [{"amount": "80", "unit": "usd", "period": "once"}],
    }
    values.update(kw)
    return OfferTerms.model_validate(values)


def projection(**kw):
    return material_projection(normalize_terms(terms(**kw), has_trusted_evidence=False))


def digest(**kw) -> str:
    return material_digest(projection(**kw))


def test_different_units_and_periods_are_kept_apart_and_never_summed():
    mixed = projection(amounts=[
        {"amount": "80", "unit": "usd", "period": "once"},
        {"amount": "5", "unit": "usd", "period": "month"},
        {"amount": "5000", "unit": "requests", "period": "month"},
    ])
    assert len(mixed["amounts"]) == 3 and {a["amount"] for a in mixed["amounts"]} == {"80", "5", "5000"}
    summed = digest(amounts=[{"amount": "85", "unit": "usd", "period": "month"}])
    assert summed != material_digest(mixed)  # «85 в месяц» — другой факт, а не сумма 80 + 5


def test_the_digest_ignores_wording_url_tracking_and_ordering_but_not_material_terms():
    base = digest()
    assert digest(description="совсем другая формулировка", service_name="ACME Inc.") == base
    assert digest(canonical_url="https://acme.example/free?utm_source=tg&gclid=1") == base
    assert digest(amounts=[{"amount": "80.00", "unit": "usd", "period": "once", "conditions": "для новых"}]) == base
    two = [{"amount": "5", "unit": "usd", "period": "month"}, {"amount": "80", "unit": "usd", "period": "once"}]
    assert digest(amounts=two) == digest(amounts=list(reversed(two)))
    for changed in (
        {"amounts": [{"amount": "80", "unit": "usd", "period": "month"}]},
        {"amounts": [{"amount": "81", "unit": "usd", "period": "once"}]},
        {"amounts": [{"amount": "80", "unit": "usd", "period": "once", "scope": "project"}]},
        {"card_requirement": "debit"},
        {"geo_allow": ["US"]},
        {"eligibility": "только новые аккаунты"},
        {"expires_at": "2027-01-01T00:00:00.000000Z"},
        {"promo_term": "90 дней"},
    ):
        assert digest(**changed) != base, changed


def test_unknown_card_and_empty_geo_never_become_facts_without_trusted_evidence():
    claimed = terms(card_requirement="none", geo_allow=[])
    unproven = normalize_terms(claimed, has_trusted_evidence=False)
    assert unproven["card_requirement"] == "unknown" and unproven["geo_allow"] is None
    proven = normalize_terms(claimed, has_trusted_evidence=True)
    assert proven["card_requirement"] == "none" and proven["geo_allow"] == []
    assert normalize_terms(terms(), has_trusted_evidence=False)["card_requirement"] == "unknown"  # по умолчанию — неизвестно


def test_canonical_url_drops_only_allowlisted_tracking_and_keeps_meaningful_parameters():
    assert canonical_url("HTTPS://Acme.Example:443/free/?utm_campaign=x&plan=pro&fbclid=9#top") == "https://acme.example/free?plan=pro"
    assert canonical_url("https://acme.example/free?promo=SPRING&utm_medium=tg") == "https://acme.example/free?promo=SPRING"
    assert canonical_url("http://acme.example:8080/a") == "http://acme.example:8080/a"


def test_comparison_separates_enrichment_loss_and_real_change():
    base = projection(card_requirement="debit", expires_at="2027-01-01T00:00:00.000000Z")
    assert compare_terms(base, base).kind == "same"

    enriched = compare_terms(projection(), projection(card_requirement="debit", geo_allow=["US"]))
    assert enriched.kind == "enriched" and set(enriched.gained) == {"card_requirement", "geo_allow"}  # unknown → known

    lost = compare_terms(base, projection(card_requirement="debit"))
    assert lost.kind == "uncertain" and lost.lost == ("expires_at",)  # известное стало неизвестным

    changed = compare_terms(base, projection(card_requirement="credit", expires_at="2027-01-01T00:00:00.000000Z"))
    assert changed.kind == "material_change" and changed.changed == ("card_requirement",)

    mixed = compare_terms(base, projection(card_requirement="credit"))  # одно изменено, другое потеряно — всё равно изменение
    assert mixed.kind == "material_change" and mixed.lost == ("expires_at",)


def test_amount_level_comparison():
    once = projection(amounts=[{"amount": "80", "unit": "usd", "period": "once"}])
    assert compare_terms(once, projection(amounts=[{"amount": "80", "unit": "usd", "period": "month"}])).kind == "material_change"
    assert compare_terms(once, projection(amounts=[{"amount": "90", "unit": "usd", "period": "once"}])).kind == "material_change"
    more = projection(amounts=[{"amount": "80", "unit": "usd", "period": "once"}, {"amount": "5000", "unit": "requests", "period": "month"}])
    assert compare_terms(once, more).kind == "enriched"  # появилась ещё одна сумма — неполный черновик дополнен
    assert compare_terms(more, once).kind == "uncertain"  # сумма исчезла — нужна сверка, а не новая акция
    unknown_period = projection(amounts=[{"amount": "80", "unit": "usd"}])
    assert compare_terms(unknown_period, once).kind == "enriched"  # период стал известным
    assert compare_terms(once, unknown_period).kind == "uncertain"


def test_a_draft_cannot_carry_server_owned_fields():
    good = {"terms": terms().model_dump(mode="json"), "profile_ref": PROFILE}
    assert FindingDraft.model_validate(good).credentials_in_post is False
    for extra in ("verified_live", "status", "favorite", "decision", "verification_status", "verified_at"):
        with pytest.raises(ValidationError):
            FindingDraft.model_validate({**good, extra: True})


@pytest.mark.parametrize(
    "bad",
    [
        {"amount": "1", "unit": "credits"},  # credits без метки единицы
        {"amount": "1", "unit": "usd", "unit_label": "тугрики"},  # usd с меткой
        {"amount": "-1", "unit": "usd"},
        {"amount": "1.0000000000001", "unit": "usd"},
        {"amount": 5, "unit": "usd"},  # число вместо строки Decimal
        {"amount": "1", "unit": "usd", "period": "weekly"},
        {"amount": "1", "unit": "usd", "extra": 1},
    ],
)
def test_amounts_follow_the_wire_rules(bad):
    with pytest.raises(ValidationError):
        Amount.model_validate(bad)


@pytest.mark.parametrize(
    "bad",
    [
        {"geo_allow": ["us"]},  # не верхний регистр
        {"geo_allow": ["USA"]},
        {"geo_deny": ["US", "US"]},
        {"service_id": "Bad Service!"},  # заглавные, пробел и знак — не имя из закрытой конфигурации
        {"service_id": "a" * 129},
        {"offer_kind": "vpn"},
        {"card_requirement": "maybe"},
        {"starts_at": "вчера"},
    ],
)
def test_terms_reject_loose_values(bad):
    with pytest.raises(ValidationError):
        terms(**bad)


def test_a_known_amount_may_carry_unknown_period_and_scope_explicitly():
    amount = Amount(amount=None, unit="credits", unit_label="кредиты")
    assert amount.period.value == "unknown" and amount.scope.value == "unknown" and amount.amount is None


def test_equivalent_unicode_spellings_give_one_digest():
    assert digest(promo_term="caf\u00e9") == digest(promo_term="cafe\u0301")
