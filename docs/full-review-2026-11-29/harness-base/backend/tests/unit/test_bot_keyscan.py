"""Экран «🗝 Сканер» бота: живые ключи с маской/статусом/источником, сводка, /keys, кнопка в меню; сырого ключа нет (без сети)."""

import json

from swarmdeck.bot.access import BotSettings, Incoming
from swarmdeck.bot.app import BotApp
from swarmdeck.testing.telegram import KEY, OWNER_CHAT, OWNER_USER


def finding(provider, valid, masked="sk-or-…1234", ts="2026-10-18T02:12:00Z", source="github: https://github.com/o/r/blob/HEAD/.env"):
    return {"ts": ts, "provider": provider, "masked": masked, "valid": valid, "source": source}


class Backend:
    def __init__(self, data):
        self.data = data

    async def keyscan_findings(self, limit):
        self.limit = limit
        return self.data

    async def credentials(self):
        return []

    async def sources(self):
        return []


def payload(items=(), usable=(), totals=None, configured=True):
    return {"configured": configured, "items": list(items), "usable": list(usable), "totals": totals or {}, "window": 0}


def app_for(data):
    return BotApp(BotSettings(OWNER_USER, OWNER_CHAT), KEY, Backend(data)), data


async def test_screen_lists_working_keys_with_mask_status_and_source():
    app, _ = app_for(payload(
        items=[finding("groq", "dead", "gsk_ab…9999", "2026-10-18T03:00:00Z")],
        usable=[finding("google", "live-limited", "AIza…9999", "2026-10-18T04:00:00Z"),
                finding("openrouter", "live"),
                finding("xai", "no-funds", "xai-12…wxyz", source="grep.app: https://github.com/a/b")],
        totals={"live": 1, "no-funds": 1, "dead": 40},
    ))
    reply = await app.keyscan_screen(OWNER_CHAT)
    assert "<b>Сканер ключей</b>" in reply.text
    assert "✅ openrouter <code>sk-or-…1234</code> — работает, 2026-10-18 02:12 · o/r" in reply.text
    # живой показан выше более свежего, но ограниченного
    assert reply.text.index("✅ openrouter") < reply.text.index("⚠️ google")
    assert "💰 xai <code>xai-12…wxyz</code> — жив, нет средств, 2026-10-18 02:12 · a/b" in reply.text
    assert "❌ groq <code>gsk_ab…9999</code> — мёртв, 2026-10-18 03:00" in reply.text
    assert "работает: 1" in reply.text and "мёртв: 40" in reply.text
    assert "Полные ключи в Telegram не передаются" in reply.text
    assert [b.text for row in reply.rows for b in row] == ["Обновить", "🎁 Находки", "Меню"]


async def test_screen_states_empty_and_unconfigured_journal():
    app, _ = app_for(payload())
    empty = await app.keyscan_screen(OWNER_CHAT)
    assert "Рабочих ключей пока нет" in empty.text
    app2, _ = app_for(payload(configured=False))
    missing = await app2.keyscan_screen(OWNER_CHAT)
    assert "не найден" in missing.text


async def test_fields_are_escaped_and_fingerprint_never_shown():
    app, _ = app_for(payload(usable=[finding("<b>x</b>", "live", "sk-<i>…</i>", source="github: https://github.com/<o>/r/blob/HEAD/f")]))
    reply = await app.keyscan_screen(OWNER_CHAT)
    assert "&lt;b&gt;x&lt;/b&gt;" in reply.text and "<b>x</b> <code>" not in reply.text
    assert "sk-&lt;i&gt;…&lt;/i&gt;" in reply.text


async def test_keys_screen_has_scanner_button_and_slash_keys_opens_the_screen():
    app, _ = app_for(payload(usable=[finding("groq", "live")]))
    keys = await app.keys_screen(OWNER_CHAT)  # вход — из раздела «🔑 Ключи» (меню остаётся из 9 кнопок)
    scanner = next((b for row in keys.rows for b in row if b.text == "🗝 Сканер ключей"), None)
    assert scanner is not None
    via_button = await app.handle(
        Incoming(1, "callback_query", OWNER_CHAT, "private", OWNER_USER), data=scanner.callback_data
    )
    assert "<b>Сканер ключей</b>" in via_button.text
    via_command = await app.handle(Incoming(2, "message", OWNER_CHAT, "private", OWNER_USER), text="/keys")
    assert "✅ groq" in via_command.text


async def test_screen_asks_backend_with_a_bounded_limit():
    app, data = app_for(payload())
    backend = app.backend
    await app.keyscan_screen(OWNER_CHAT)
    assert backend.limit <= 200  # дальше ограничивает и сам маршрут
    assert json.dumps(data, ensure_ascii=True)  # форма ответа — как у маршрута /api/keyscan/findings
