"""Поиск новых находок: разбор источников, нормализация service_id, дедуп кандидатов и черновик.

Без БД и без сети: здесь только чистые функции модуля. Приём в `findings` и платный вызов
Parallel проверяются на PostgreSQL (`tests/integration/test_finding_search.py`).
"""

from __future__ import annotations

import pytest

from swarmdeck.services import finding_search as fs


def post(body: str, *, source_id: str = "11111111-1111-1111-1111-111111111111", remote_id: str = "1"):
    return fs.candidate_from_post(body, source_id=source_id, remote_id=remote_id)


# ---- нормализация service_id ---------------------------------------------------------------------------


def test_service_id_comes_from_the_offer_host_not_from_the_channel():
    """Один сервис — один id: `oumi`, `oumi-ai`, `oumi-platform` не должны разойтись по находкам."""
    variants = [
        post("Free API credits $50 https://oumi-ai.com/free"),
        post("Free API credits $50 https://oumi-platform.com/free"),
        post("Free API credits $50 https://www.oumi.com/free"),
    ]
    assert {candidate.service_id for candidate in variants} == {"oumi"}
    assert {candidate.identity for candidate in variants} == {"oumi"}


def test_service_name_is_derived_from_the_domain_and_not_invented():
    candidate = post("Free hosting trial $20 https://acme-cloud.io/trial")
    assert candidate is not None
    assert candidate.service_name == "Acme"  # хвост `-cloud` срезан нормализацией, имя — из того же id
    assert candidate.offer_kind == "hosting"


def test_a_post_without_an_offer_host_is_not_a_candidate():
    """Ссылка на сам канал — не страница предложения: иначе «находкой» стал бы пост про пост."""
    assert post("Free credits giveaway https://t.me/somechannel") is None
    assert post("Free credits giveaway") is None
    assert post("Free credits giveaway https://user:pass@acme.example/free") is None


def test_a_post_without_offer_words_is_not_a_candidate():
    """Признак предложения ищется в тексте, а не в адресе: `/free` в ссылке ничего не обещает."""
    assert post("Сегодня прекрасная погода, гуляем https://acme.example/news") is None
    assert post("short https://acme.example/free") is None


# ---- суммы ---------------------------------------------------------------------------------------------


def test_money_requires_a_currency_sign_and_period_only_follows_the_amount():
    """«100» без валюты — не сумма; период берётся только вплотную за суммой, иначе он неизвестен."""
    assert fs.extract_amounts("Бесплатные кредиты 100 новым аккаунтам") == ()
    assert fs.extract_amounts("Get $50/month in free credits") == (
        {"amount": "50", "unit": "usd", "period": "month"},
    )
    assert fs.extract_amounts("Get $50 in free credits, paid monthly") == (
        {"amount": "50", "unit": "usd", "period": "unknown"},
    )
    assert fs.extract_amounts("Кредиты 25 USD на API") == (
        {"amount": "25", "unit": "usd", "period": "unknown"},
    )


def test_credits_and_tokens_keep_their_own_unit_and_never_become_dollars():
    """Токены и кредиты не складываются с деньгами: у них своя единица и своя подпись."""
    amounts = fs.extract_amounts("$10 and 1M tokens and 500 credits")
    assert {item["unit"] for item in amounts} == {"usd", "tokens", "credits"}
    tokens = next(item for item in amounts if item["unit"] == "tokens")
    credits = next(item for item in amounts if item["unit"] == "credits")
    assert tokens["amount"] == "1000000" and "unit_label" not in tokens
    assert credits["amount"] == "500" and credits["unit_label"] == "credits"


def test_one_figure_is_counted_once_even_with_two_units_around_it():
    """«$20 credits» — это 20 кредитов, а не 20 долларов И 20 кредитов: сумма не удваивается."""
    assert fs.extract_amounts("$20 credits for a new account") == (
        {"amount": "20", "unit": "credits", "period": "unknown", "unit_label": "credits"},
    )
    assert fs.extract_amounts("$20 and $20 credits") == (
        {"amount": "20", "unit": "credits", "period": "unknown", "unit_label": "credits"},
        {"amount": "20", "unit": "usd", "period": "unknown"},
    )


def test_zero_and_absurd_amounts_are_dropped():
    assert fs.extract_amounts("$0 free credits") == ()
    assert fs.extract_amounts("$999999999999999 free credits") == ()


# ---- тип предложения -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("free proxy socks5 trial", "proxy"),
        ("free hosting vps trial", "hosting"),
        ("free api key for gpt model", "llm"),
        ("free credits for a new account", "other"),
    ],
)
def test_offer_kind_uses_the_words_of_the_source(text, kind):
    assert fs.offer_kind_for(text) == kind


# ---- дедупликация --------------------------------------------------------------------------------------


def test_dedupe_keeps_one_candidate_per_service_and_the_richest_one():
    """Пост Telegram и результат поиска про один сервис — один кандидат: иначе две ревизии и две карточки."""
    thin = post("Free credits https://oumi-ai.com/free", source_id="s", remote_id="1")
    rich = post("Free credits $50/month and 1M tokens https://oumi.com/free", source_id="s", remote_id="2")
    other = post("Free hosting trial https://acme.example/free", source_id="s", remote_id="3")
    chosen = fs.dedupe([thin, rich, other])
    assert len(chosen) == 2
    oumi = next(item for item in chosen if item.service_id == "oumi")
    assert oumi.canonical_url == "https://oumi.com/free" and len(oumi.amounts) == 2


def test_dedupe_is_deterministic_when_candidates_are_equally_rich():
    left = post("Free credits https://a.example/free", source_id="s", remote_id="1")
    right = post("Free credits https://a.example/free", source_id="s", remote_id="2")
    assert fs.dedupe([left, right]) == fs.dedupe([right, left])
    assert len(fs.dedupe([left, right])) == 1


def test_dedupe_collapses_the_same_service_even_when_the_kind_was_read_differently():
    """Тип выводится из тех же слов и «плавает»: один сервис за проход — одна карточка.

    Ключ идентичности `offer_identities` тип включает, поэтому два типа одного сервиса дали бы
    две карточки — тот самый шум, ради устранения которого проход и появился.
    """
    key_offer = post("Free api key https://acme.example/api", source_id="s", remote_id="1")
    credits = post("Free credits for new accounts https://acme.example/api", source_id="s", remote_id="2")
    assert key_offer.offer_kind == "llm" and credits.offer_kind == "other"
    assert len(fs.dedupe([key_offer, credits])) == 1


# ---- черновик ------------------------------------------------------------------------------------------


def test_draft_never_claims_verification_and_leaves_unknown_fields_empty():
    """Фоновый поиск не читал страницу оффера: карточка не может быть подтверждённой, а неизвестное — не догадка."""
    candidate = post("Free credits $50 https://acme.io/free")
    draft = fs.draft_for(candidate)
    assert draft["evidence_ids"] == [] and draft["is_referral"] is False
    terms = draft["terms"]
    assert "card_requirement" not in terms and "geo_allow" not in terms and "expires_at" not in terms
    assert terms["service_id"] == "acme" and terms["amounts"] == [
        {"amount": "50", "unit": "usd", "period": "unknown"}
    ]


def test_secret_in_a_post_is_redacted_and_flagged():
    """Ключ из поста в карточку не копируется: текст вычищается, флаг `credentials_in_post` поднимается."""
    body = "Free api key sk-" + "a" * 32 + " and $20 credits https://acme.example/free"
    candidate = post(body)
    assert candidate is not None
    assert "sk-" + "a" * 32 not in candidate.description
    assert candidate.credentials_in_post is True
    assert fs.draft_for(candidate)["credentials_in_post"] is True


def test_a_clean_post_does_not_raise_the_secret_flag():
    candidate = post("Free credits $50 https://acme.io/free")
    assert candidate.credentials_in_post is False
    assert fs.draft_for(candidate)["credentials_in_post"] is False


# ---- результаты поиска ---------------------------------------------------------------------------------


def test_search_result_without_offer_words_is_skipped():
    assert fs.candidate_from_result("Acme pricing", "https://acme.example/pricing", "цены на планы", source="parallel") is None
    found = fs.candidate_from_result(
        "Acme free tier", "https://acme.example/free", "Free API credits $100 for new accounts", source="parallel"
    )
    assert found is not None and found.source == "parallel" and found.amounts == (
        {"amount": "100", "unit": "usd", "period": "unknown"},
    )


def test_stats_line_names_the_sources_and_the_outcome():
    line = fs.format_stats(
        {"scanned": 3, "candidates": 2, "created": 1, "duplicates": 1, "uncertain": 0, "rejected": 0, "sources": ["telegram"]}
    )
    assert "постов: 3" in line and "создано: 1" in line and "источники: telegram" in line
