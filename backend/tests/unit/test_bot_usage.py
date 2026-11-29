"""Экран «Расход» бота: сутки, неделя, топ моделей; HTML из имён моделей экранируется (без сети)."""

from swarmdeck.bot.access import BotSettings
from swarmdeck.bot.app import BotApp
from swarmdeck.testing.telegram import KEY, OWNER_CHAT, OWNER_USER


def totals(requests, cost, unknown=0):
    return {"llm_requests": requests, "known_cost_usd": cost, "unknown_cost_count": unknown, "tokens_in": 10 * requests, "tokens_out": requests}


class Backend:
    async def usage(self, period):
        if period == "24h":
            return {"totals": totals(2, "0.5"), "by_model": []}
        models = [{"model": f"m{i}", "totals": totals(i, "0.1")} for i in range(1, 8)] + [{"model": "<b>x</b>", "totals": totals(9, "1")}]
        return {"totals": totals(20, "3", unknown=2), "by_model": models}


class KeyedBackend(Backend):
    async def usage(self, period):
        report = await super().usage(period)
        if period == "7d":
            report["by_account"] = [
                {"account_ref": None, "totals": totals(50, "0")},  # без подписи — в разрез не входит
                {"account_ref": "openrouter:основной", "totals": totals(12, "2.5")},
                {"account_ref": "<i>evil</i>:k", "totals": totals(3, "0.1")},
            ]
        return report


async def test_usage_screen_lists_keys_by_requests_escaped_and_skips_unlabelled_spend():
    text = (await BotApp(BotSettings(OWNER_USER, OWNER_CHAT), KEY, KeyedBackend()).usage_screen(OWNER_CHAT)).text
    assert "<b>Ключи за 7 дней</b>" in text and "openrouter:основной: 12 зап., $2.5" in text
    assert "&lt;i&gt;evil&lt;/i&gt;:k: 3 зап." in text and "<i>evil" not in text and ": 50 зап." not in text
    assert text.index("openrouter:основной") < text.index("&lt;i&gt;evil")
    assert "Ключи за 7 дней" not in (await BotApp(BotSettings(OWNER_USER, OWNER_CHAT), KEY, Backend()).usage_screen(OWNER_CHAT)).text


async def test_usage_screen_shows_day_week_and_top_five_models_escaped():
    app = BotApp(BotSettings(OWNER_USER, OWNER_CHAT), KEY, Backend())
    reply = await app.usage_screen(OWNER_CHAT)
    text = reply.text
    assert "За сутки: запросов 2, известная стоимость $0.5" in text
    assert "За 7 дней: запросов 20" in text and "неизвестная стоимость у 2" in text
    assert "&lt;b&gt;x&lt;/b&gt;: 9 зап." in text and "<b>x</b>" not in text
    assert text.count(" зап.") == 5 and "m7: 7 зап." in text and "m2: 2" not in text
    assert "Неизвестной стоимости нет." not in text


async def test_setup_screen_lists_done_and_missing_steps_and_escapes_text():
    class SetupBackend:
        async def setup(self):
            return [
                {"key": "key", "title": "Ключ подключён", "done": True, "hint": "h", "where": "/keys"},
                {"key": "search", "title": "Поиск <b>x</b>", "done": False, "hint": "Нужен SearXNG & ключ", "where": ""},
            ]

    app = BotApp(BotSettings(OWNER_USER, OWNER_CHAT), KEY, SetupBackend())
    text = (await app.setup_screen(OWNER_CHAT)).text
    assert "Осталось: 1 из 2." in text and "✅ Ключ подключён" in text and "⬜ Поиск &lt;b&gt;x&lt;/b&gt;" in text
    assert "Нужен SearXNG &amp; ключ" in text and "<b>x</b>" not in text
