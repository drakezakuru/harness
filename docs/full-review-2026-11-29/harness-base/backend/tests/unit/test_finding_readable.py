"""Читаемое представление находки: сумма с подписью, явные пробелы, способ доступа."""

from __future__ import annotations

from swarmdeck.services import finding_readable as fr


def test_amount_has_label_and_period():
    """«125» без подписи — бред; «$125 разово» — ответ."""
    terms = {"amounts": [{"amount": "125", "unit": "usd", "period": "once"}]}
    assert fr.amount_text(terms) == "$125 разово"


def test_amount_with_scope_explains_what_for():
    terms = {"amounts": [{"amount": "50", "unit": "usd", "period": "month", "scope": "api"}]}
    text = fr.amount_text(terms)
    assert "$50" in text and "на API" in text and "в месяц" in text


def test_credits_need_unit_label():
    terms = {"amounts": [{"amount": "500", "unit": "credits", "unit_label": "на inference"}]}
    text = fr.amount_text(terms)
    assert "500" in text and "на inference" in text


def test_missing_amount_is_named_not_silent():
    assert fr.amount_text({}) == "сумма не указана в источнике"
    assert fr.amount_text({"amounts": []}) == "сумма не указана в источнике"


def test_card_unknown_is_a_gap_not_an_answer():
    """«Карта: unknown» читается как ответ — должно быть «не проверено»."""
    assert fr.card_text({"card_requirement": "unknown"}) == "не проверено: нужна ли карта"
    assert fr.card_text({}) == "не проверено: нужна ли карта"


def test_card_known_values_are_answers():
    assert fr.card_text({"card_requirement": "none"}) == "карта не нужна"
    assert "дебетовая" in fr.card_text({"card_requirement": "debit"})
    assert "виртуальная" in fr.card_text({"card_requirement": "vcc"})


def test_access_method_is_explained():
    assert "прямой API" in fr.access_text({"access_method": "direct_api"})
    assert "мост" in fr.access_text({"access_method": "needs_bridge"})
    assert "CLI" in fr.access_text({"access_method": "cli_or_ide"})
    assert "веб" in fr.access_text({"access_method": "web_only"})
    assert "не выяснен" in fr.access_text({})


def test_expiry_prefers_date_then_promo_term():
    assert fr.expiry_text({"expires_at": "2026-12-31"}) == "до 2026-12-31"
    assert "условие" in fr.expiry_text({"promo_term": "до конца месяца"})
    assert "не проверено" in fr.expiry_text({})


def test_gaps_lists_only_what_is_really_missing():
    """Если карта известна — это не пробел."""
    terms = {"card_requirement": "none", "geo_allow": [], "eligibility": "новые клиенты", "expires_at": "2026-12-31", "access_method": "direct_api"}
    result = fr.readable("svc", terms)
    assert "нужна ли карта" not in result.gaps
    assert "гео-ограничения" not in result.gaps
    assert "кто может получить" not in result.gaps
    assert "срок действия" not in result.gaps
    assert "способ доступа" not in result.gaps


def test_gaps_lists_everything_missing_for_empty_terms():
    result = fr.readable("svc", {})
    assert set(result.gaps) == {
        "нужна ли карта",
        "гео-ограничения",
        "кто может получить",
        "срок действия",
        "способ доступа",
    }


def test_readable_keeps_importance_and_worth():
    result = fr.readable("svc", {}, {"importance": 4, "worth_score": 7})
    assert result.importance == 4
    assert result.worth == 7


def test_readable_truncates_long_summary():
    result = fr.readable("svc", {"description": "x" * 500})
    assert len(result.summary) <= 220 and result.summary.endswith("…")


def test_lines_are_human_readable():
    result = fr.readable(
        "oumi",
        {
            "description": "$50 кредитов",
            "amounts": [{"amount": "50", "unit": "usd", "period": "once"}],
            "card_requirement": "none",
            "access_method": "direct_api",
            "eligibility": "новые клиенты",
            "expires_at": "2026-12-31",
            "geo_allow": ["US"],
        },
        {"importance": 5},
    )
    text = "\n".join(result.as_lines())
    assert "$50 разово" in text
    assert "прямой API" in text
    assert "карта не нужна" in text
    assert "Важность: 5/5" in text
    assert "Не проверено" not in text  # все поля заполнены
