"""Тесты оценщика раздач: ценность, усилия, жёсткие стопы."""

from swarmdeck.services import offer_evaluator as oe


def offer(**kw):
    base = dict(service="Test", text="триал 7 дней, $100 кредитов", official_url="https://x/pricing",
                claimed_value_usd=100.0, claimed_models=("kimi-k3", "glm-5.3"), steps=("регаемся", "выбираем триал"),
                claims_verified=True, terms_changed=False)
    base.update(kw)
    return oe.OfferInput(**base)


# ---- жёсткие стопы -----------------------------------------------------------------------------


def test_generated_card_is_hard_stop():
    """Оффер с генерацией карты / BIN — не «обход TOS», а мошенничество с платежами."""
    a = oe.assess(offer(text="генерим карту на chkr.cc, бин 5424322339, карты хавает"))
    assert a.verdict == "skip" and a.score == 0
    assert "payment_fraud" in a.risks


def test_bin_alone_detected():
    assert oe.detect_payment_fraud("бин 5424322339, ip ставил США")
    assert oe.detect_payment_fraud("карту из генератора возьми")


def test_legit_card_mention_is_not_fraud():
    """«No credit card required» — не мошенничество."""
    assert not oe.detect_payment_fraud("на странице заявлено No credit card required")


def test_mismatch_terms_is_skip():
    a = oe.assess(offer(terms_changed=True, steps=("регистрация в Slack", "аккаунт в Dash")))
    assert a.verdict == "skip" and "mismatch" in a.risks


# ---- обычные оценки ----------------------------------------------------------------------------


def test_verified_free_offer_is_worth():
    a = oe.assess(offer(steps=("регаемся", "берём ключ")))
    assert a.verdict == "worth" and a.score >= 60


def test_card_requirement_goes_to_owner():
    a = oe.assess(offer(text="нужна карта для активации"))
    assert a.verdict == "needs_owner" and "needs_card" in a.risks


def test_phone_requirement_goes_to_owner():
    a = oe.assess(offer(text="нужен номер телефона и смс"))
    assert a.verdict == "needs_owner" and "needs_phone" in a.risks


def test_unverified_claims_go_to_owner():
    a = oe.assess(offer(claims_verified=False))
    assert a.verdict == "needs_owner" and "unverified_claims" in a.risks


def test_many_steps_lower_score():
    few = oe.assess(offer(steps=("a",)))
    many = oe.assess(offer(steps=tuple("abcdefghij")))
    assert few.score > many.score


def test_value_raises_score():
    low = oe.assess(offer(claimed_value_usd=5))
    high = oe.assess(offer(claimed_value_usd=200))
    assert high.score > low.score


def test_effort_labels():
    assert oe.effort_label(1) == "низкие"
    assert oe.effort_label(4) == "средние"
    assert oe.effort_label(9) == "высокие"


def test_format_verdict_is_one_line():
    line = oe.format_verdict(oe.assess(offer()), "Mistral")
    assert "Mistral" in line and ("стоит" in line or "решает владелец" in line)


# ---- хелперы входа ----------------------------------------------------------------------------


def test_extract_value_usd():
    assert oe.extract_value_usd("$100 free credits") == 100.0
    assert oe.extract_value_usd("$2.00 Welcome Credit") == 2.0
    assert oe.extract_value_usd("без долларов") is None


def test_mismatch_by_hosts_flags_foreign_domains():
    # кейс Devin 2026-10-17: оффер про devin, а шаги — регистрации в чужих сервисах
    steps = "1. Зарегистрируйся на https://slack.com\n2. Поставь из https://dashpup.ai"
    assert oe.mismatch_by_hosts(steps, "https://docs.devin.ai/desktop/models") is True


def test_mismatch_by_hosts_accepts_own_domain_and_oauth():
    steps = "1. Открой https://evolink.ai/signup\n2. Войди через https://github.com/login/oauth"
    assert oe.mismatch_by_hosts(steps, "https://evolink.ai/signup") is False


def test_mismatch_by_hosts_no_verdict_without_data():
    assert oe.mismatch_by_hosts("просто слова без доменов", "https://evolink.ai/") is False
    assert oe.mismatch_by_hosts("https://slack.com", None) is False
