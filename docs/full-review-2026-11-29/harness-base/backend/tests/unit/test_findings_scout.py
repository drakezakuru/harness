"""Поиск находок: джоба отбирает сырьё и ставит задачу искателю, не создавая находок в обход гейтов."""

import inspect

import pytest

from swarmdeck.services.jobspecs import findings_scout


def test_the_job_runs_every_six_hours_and_needs_the_owner():
    assert findings_scout.NAME == "findings_scout"
    assert findings_scout.SCHEDULE["expression"] == "40 */6 * * *"
    assert findings_scout.REQUIRES_OWNER is True
    assert findings_scout.NEEDS_NETWORK is True


def test_handler_returns_a_spec_not_a_coroutine():
    """`discover_specs` зовёт handler(ctx) синхронно и ждёт JobSpec.

    Async-обёртка давала корутину: job молча не регистрировался, а предупреждение
    «coroutine was never awaited» было единственным следом."""
    assert not inspect.iscoroutinefunction(findings_scout.handler)


def test_short_and_empty_posts_are_not_offers():
    assert findings_scout._looks_like_offer("") is False
    assert findings_scout._looks_like_offer("репост") is False
    # длинный пост без признаков предложения — тоже не повод идти проверять
    assert findings_scout._looks_like_offer("погода на завтра обещает дождь. " * 10) is False


def test_a_news_item_with_a_weak_marker_is_not_an_offer():
    """На живом сырье «Apple ограничила покупку iPhone» проходило по слову «покупка» и уходило искателю."""
    news = "Apple ввела ограничение на покупку iPhone Duo из-за высокого спроса и ограниченных поставок. " * 2
    assert findings_scout._looks_like_offer(news) is False
    # «бесплатная доставка» — тоже не находка: нет технического контекста
    assert findings_scout._looks_like_offer("Бесплатная доставка по всей стране при заказе от 3000 рублей. " * 2) is False


@pytest.mark.parametrize(
    "body",
    [
        "Бесплатные кредиты на API для разработчиков, 5$ каждому новому аккаунту, без карты. " * 2,
        "Free tier: 1M tokens per month, api key in dashboard, no credit card required. " * 2,
        "Тариф Pro даёт 200 запросов к API в сутки бесплатно, промо до конца месяца. " * 2,
        "Новый trial на $50 credits, лимит 10 rpm, ключ выдаётся сразу. " * 2,
    ],
)
def test_an_offer_is_recognised_by_cheap_markers(body):
    assert findings_scout._looks_like_offer(body) is True


def test_the_material_carries_the_link_and_an_excerpt_not_the_whole_post():
    body = "Бесплатные кредиты " * 200
    material = findings_scout._material("лента «X»", "Заголовок", "https://a.example/x", body, None)
    assert "https://a.example/x" in material and "Заголовок" in material
    assert len(material) < 800  # тело не пересылается целиком: оно уже в источнике


def test_the_goal_names_the_source_limits_and_the_gates():
    goal = findings_scout._goal(["- [лента] a — https://a.example"], 42)
    assert "42" in goal and "draft_finding" in goal
    assert "не публикуй" in goal and "не трать денег" in goal


def test_without_offer_material_nothing_is_selected():
    """Пустой отбор не должен плодить задачу: иначе каждые 6 часов рой получает «искать нечего»."""
    materials, scanned = findings_scout._select(
        [{"title": "погода", "url": None, "body": "дождь", "published_at": None, "feed_title": "X"}],
    )
    assert materials == [] and scanned == 1


def test_material_from_both_sources_is_selected_and_trimmed_to_the_limit():
    body = "Бесплатные кредиты на API, без карты, $5 каждому. " * 3
    feeds = [
        {"title": f"t{i}", "url": f"https://a.example/{i}", "body": body,
         "published_at": None, "feed_title": "Лента"}
        for i in range(40)
    ]
    materials, scanned = findings_scout._select(feeds)
    assert len(materials) == 40 and scanned == 40
    assert all("лента" in m for m in materials)
