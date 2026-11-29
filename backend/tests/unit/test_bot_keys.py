"""Экран «Ключи» бота: маски, состояние, худшее здоровье среди источников, экранирование; секрет бот не видит (без сети)."""

import uuid

from swarmdeck.bot.access import BotSettings
from swarmdeck.bot.app import BotApp
from swarmdeck.testing.telegram import KEY, OWNER_CHAT, OWNER_USER


def key(provider, *, enabled=True, health="healthy", sources=(), expires=None, mask="a1b2"):
    return {"credential_id": str(uuid.uuid4()), "revision": "3", "provider": provider, "mask": mask, "manual_enabled": enabled,
            "technical_health": health, "expires_at": expires, "source_ids": [s["source_id"] for s in sources]}


def source(health):
    return {"source_id": str(uuid.uuid4()), "technical_health": health}


class Backend:
    def __init__(self, keys, sources=()):
        self.keys, self._sources = keys, list(sources)

    async def credentials(self):
        return self.keys

    async def sources(self):
        return self._sources


async def screen(keys, sources=()):
    return await BotApp(BotSettings(OWNER_USER, OWNER_CHAT), KEY, Backend(keys, sources)).keys_screen(OWNER_CHAT)


async def test_the_screen_shows_the_worst_health_of_a_key_and_its_sources_and_offers_the_opposite_action():
    dead_source, fine_source = source("dead"), source("healthy")
    reply = await screen(
        [key("acme", sources=[dead_source, fine_source]), key("calm", sources=[fine_source], expires="2026-12-01T00:00:00Z"), key("off", enabled=False), key("new", health="unverified")],
        [dead_source, fine_source],
    )
    lines = reply.text.split("\n")
    assert any(line.startswith("❌ acme …a1b2 — включён, не принят провайдером") for line in lines)
    assert any(line.startswith("✅ calm") and line.endswith("работает, до 2026-12-01") for line in lines)
    assert any(line.startswith("⏸ off") and "выключен" in line for line in lines) and any(line.startswith("⚠ new") and "не проверен" in line for line in lines)
    labels = [b.text for row in reply.rows for b in row]
    assert "Выключить acme …a1b2" in labels and "Включить off …a1b2" in labels and "Меню" in labels
    assert "секрет в Telegram не передаётся" in reply.text


async def test_provider_names_are_escaped_and_an_empty_list_points_to_the_panel():
    assert "&lt;b&gt;x&lt;/b&gt;" in (await screen([key("<b>x</b>")])).text
    empty = await screen([])
    assert "Ключей нет" in empty.text and "панели" in empty.text and [b.text for row in empty.rows for b in row] == ["➕ Мост", "🗝 Сканер ключей", "🎁 Находки парсеров", "Обновить", "Меню"]
