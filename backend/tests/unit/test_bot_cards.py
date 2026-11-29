from swarmdeck.bot.cards import finding_text


def card(**terms):
    base = {"service_name": "Acme", "canonical_url": "https://acme.example/x", "amounts": [], "card_requirement": "unknown"}
    return {"terms": {**base, **terms}, "status": "new", "favorite": False, "verification_status": "unconfirmed"}


def test_dynamic_fields_are_escaped_and_unsafe_links_are_dropped():
    text = finding_text(card(service_name="<b>Evil</b> & Co", canonical_url="javascript:alert(1)"))
    assert "&lt;b&gt;Evil&lt;/b&gt; &amp; Co" in text and "javascript" not in text and "<b>Evil" not in text


def test_unknowns_stay_unknown_and_sums_are_not_merged():
    text = finding_text(card(amounts=[{"amount": "80", "unit": "usd", "period": "once"}, {"amount": None, "unit": "credits", "unit_label": "кредитов", "period": "month"}]))
    assert "80 usd разово, ? кредитов в месяц" in text and "карта: неизвестно" in text and "Условия не подтверждены." in text


def test_confirmed_cards_do_not_claim_missing_proof_and_decisions_are_shown():
    done = {**card(card_requirement="debit"), "verification_status": "confirmed_terms", "status": "skip", "favorite": True}
    text = finding_text(done)
    assert "не подтверждены" not in text and "Статус: пропущена" in text and "★ в избранном" in text and "нужна карта" in text


def test_a_referral_card_warns_the_owner():
    assert "реферальная" in finding_text({**card(), "is_referral": True})
    assert "реферальная" not in finding_text(card())


def test_a_card_with_maximal_valid_fields_fits_one_telegram_message():
    wide = "я" * 256  # 512 байт — предел поля
    amounts = [{"amount": "1" * 30, "unit": "credits", "unit_label": wide, "period": "month"} for _ in range(3)]
    text = finding_text(card(service_name="Я" * 256, amounts=amounts, canonical_url="https://acme.example/" + "a" * 2000))
    assert len(text) < 4096 and "Находка:" in text and "Ссылка слишком длинная" in text and "https://acme.example/aaa" not in text
    assert "https://acme.example/x" in finding_text(card())  # обычная ссылка остаётся ссылкой


def test_claim_route_line_explains_each_reason_in_plain_words_and_escapes_unknown_codes():
    from swarmdeck.bot.cards import claim_route_line

    # канон 2026-10-15: кодов причин-барьеров нет; неизвестный код показывается как есть
    line = claim_route_line("owner_only", ["C3", "C4", "A10"])
    assert line == "Получение: получить придётся самому (C3; C4; A10)"
    assert claim_route_line("refused", ["C15"]) == "Получение: остановлено по границе проекта (dontdo) (C15)"
    assert claim_route_line("auto", []) == "Получение: можно получить автоматически"
    assert "&lt;" in claim_route_line("owner_only", ["<b>"])
