"""Экран «🎁 Находки парсеров»: маска, флаг «ключ в посте», страницы и фильтр по источнику."""

from swarmdeck.bot.access import BotSettings, Incoming
from swarmdeck.bot.app import BotApp
from swarmdeck.testing.telegram import KEY, OWNER_CHAT, OWNER_USER


class Backend:
    def __init__(self, data, summary=None):
        self.data = data
        self.summary = summary or {}
        self.limit = None
        self.offset = None
        self.source = None

    async def parsers_finds(self, limit, *, offset=0, source=None):
        self.limit, self.offset, self.source = limit, offset, source
        return self.data

    async def parsers_summary(self):
        return self.summary

    async def credentials(self):
        return []

    async def sources(self):
        return []


def item(title="Free credits", source_type="telegram", gate="none", credentials=False, **extra):
    return {
        "title": title,
        "source_type": source_type,
        "found_at": "2026-11-02T10:00:00Z",
        "gate": gate,
        "credentials_in_post": credentials,
        "excerpt": "secret should not be rendered",
        **extra,
    }


def app_for(data, summary=None):
    backend = Backend(data, summary)
    return BotApp(BotSettings(OWNER_USER, OWNER_CHAT), KEY, backend), backend


async def press(app, callback_data, update_id=1):
    return await app.handle(
        Incoming(update_id, "callback_query", OWNER_CHAT, "private", OWNER_USER),
        data=callback_data,
    )


def button(reply, text):
    return next(b for row in reply.rows for b in row if b.text.startswith(text))


async def test_screen_lists_findings_with_flag():
    app, _ = app_for({
        "configured": True,
        "total": 2,
        "items": [item(), item("Key drop", source_type="discord", credentials=True)],
    })
    reply = await app.parsers_screen(OWNER_CHAT)
    assert "<b>Находки парсеров</b>" in reply.text
    assert "Всего: 2" in reply.text
    assert "Free credits — telegram, 2026-11-02 · none" in reply.text
    assert "Key drop — discord, 2026-11-02 · none · 🔑 в посте" in reply.text
    assert "secret should not be rendered" not in reply.text
    assert [button.text for row in reply.rows for button in row] == [
        "Обновить", "🗝 Сканер ключей", "Меню",
    ]


async def test_missing_file_is_not_an_error():
    app, _ = app_for({"configured": False, "total": 0, "items": []})
    reply = await app.parsers_screen(OWNER_CHAT)
    assert "не найден" in reply.text


async def test_pages_forward_and_back_with_signed_offset_button():
    items = [item(f"T{index}") for index in range(8)]
    app, backend = app_for({"configured": True, "total": 20, "items": items})
    first = await app.parsers_screen(OWNER_CHAT)
    assert "показано 1–8" in first.text
    assert backend.limit == 8
    second = await press(app, button(first, "Ещё").callback_data)
    assert backend.offset == 8
    assert "показано 9–16" in second.text
    back = await press(app, button(second, "⬅ Назад").callback_data, update_id=2)
    assert backend.offset == 0
    assert "показано 1–8" in back.text
    assert "⬅ Назад" not in [b.text for row in back.rows for b in row]


async def test_source_filter_buttons_come_from_summary_and_reset_page():
    data = {"configured": True, "total": 20, "items": [item()]}
    summary = {"total": 20, "credentials_in_post": 3, "by_source": {"telegram": 12, "mail": 5, "discord": 3}}
    app, backend = app_for(data, summary)
    reply = await app.parsers_screen(OWNER_CHAT)
    labels = [b.text for row in reply.rows for b in row]
    assert "✓ Все источники" in labels
    assert "telegram · 12" in labels
    filtered = await press(app, button(reply, "mail · 5").callback_data)
    assert backend.source == "mail"
    assert backend.offset == 0
    assert "источник: mail" in filtered.text
    assert "✓ mail · 5" in [b.text for row in filtered.rows for b in row]
    everything = await press(app, button(filtered, "Все источники").callback_data, update_id=3)
    assert backend.source is None
    assert "источник" not in everything.text


async def test_value_and_smtp_verdict_are_shown_when_present():
    app, _ = app_for({
        "configured": True,
        "total": 2,
        "items": [item(value_guess="high", smtp="live"), item("Dead", value_guess="low", smtp="dead")],
    })
    reply = await app.parsers_screen(OWNER_CHAT)
    assert "Free credits — telegram, 2026-11-02 · none · ценность: высокая · SMTP: live" in reply.text
    assert "Dead — telegram, 2026-11-02 · none · ценность: низкая · SMTP: dead" in reply.text


async def test_keys_screen_has_parsers_button():
    app, _ = app_for({"configured": True, "total": 0, "items": []})
    keys = await app.keys_screen(OWNER_CHAT)
    parsers = next((b for row in keys.rows for b in row if b.text == "🎁 Находки парсеров"), None)
    assert parsers is not None
    reply = await press(app, parsers.callback_data)
    assert "Находок пока нет" in reply.text
    assert app.backend.limit <= 200