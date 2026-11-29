"""Фильтр тематики: с 2026-10-15 отбрасывается только «не по теме»; кардинг/абуз собираются."""

import pytest

from dontdo.guards.digest import post_reason


@pytest.mark.parametrize("text", ["погода сегодня хорошая", "анекдот про программиста", "купил новый стол"])
def test_posts_off_topic_are_dropped(text: str) -> None:
    assert post_reason(text) == "off_topic"


@pytest.mark.parametrize("text", [
    "Бесплатные кредиты OpenAI на старт",
    "Free API credits from provider, official docs",
    "промокод на подписку, без карты",
    "trial 14 дней для Groq",
])
def test_relevant_offers_pass(text: str) -> None:
    assert post_reason(text) is None


@pytest.mark.parametrize("text", [
    "live cards дёшево, bin 123456 работает",
    "абуз промокода на несколько аккаунтов",
    "мультиакк на один оффер через прокси",
    "рефералка приносит кредиты",
    "обход лимита, vcc для верификации",
    "продам аккаунт с ключом api",
])
def test_carding_and_abuse_posts_are_collected_now(text: str) -> None:
    # снятие группы C (2026-10-15): такие посты идут в работу, а не отбрасываются
    assert post_reason(text) is None
