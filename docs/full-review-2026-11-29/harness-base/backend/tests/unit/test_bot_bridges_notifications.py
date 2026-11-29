from __future__ import annotations

import uuid

from swarmdeck.bot.access import BotSettings, Incoming
from swarmdeck.bot.app import BotApp
from swarmdeck.bot.backend import BackendError
from swarmdeck.bot.callbacks import decode
from swarmdeck.testing.telegram import KEY, OWNER_CHAT, OWNER_USER


class Backend:
    def __init__(self):
        self.credential_id, self.source_id = uuid.uuid4(), uuid.uuid4()
        self.key = {"credential_id": str(self.credential_id), "revision": "1", "mask": "cafe", "manual_enabled": False,
                    "provider": "bridge", "technical_health": "unverified", "source_ids": [str(self.source_id)]}
        self.source = {"source_id": str(self.source_id), "credential_id": str(self.credential_id), "revision": "1",
                       "base_url": "http://127.0.0.1:12001/v1", "model_aliases": ["fast"], "manual_enabled": False,
                       "technical_health": "unverified"}
        self._settings = {"quiet_start_utc_minute": None, "quiet_end_utc_minute": None,
                          "owner_utc_offset_minutes": 180, "digest_enabled": False, "revision": "1"}
        self.enabled_calls = []
        self.created_secret = None
        self.patch_id, self.patch_revision, self.patch_state, self.decisions = uuid.uuid4(), "1", "proposed", []

    async def credentials(self):
        return [self.key]

    async def sources(self):
        return [self.source] if self.source.get("source_id") else []

    async def bridge_urls(self):
        return ["http://127.0.0.1:12001/v1"]

    async def create_credential(self, **kwargs):
        self.created_secret = kwargs["secret"]
        self.key["mask"] = self.created_secret[-4:]
        return {**self.key, "label": kwargs["label"]}

    async def create_source(self, **kwargs):
        self.source.update(base_url=kwargs["base_url"], model_aliases=kwargs["aliases"])
        return self.source

    async def source_check(self, source_id):
        if not self.key["manual_enabled"] or not self.source["manual_enabled"]:
            raise BackendError("forbidden", 403)
        return {"availability": "healthy", "source_health": "healthy"}

    async def credential_enable(self, credential_id, *, revision, enabled):
        self.key["manual_enabled"] = enabled
        self.key["revision"] = str(int(revision) + 1)
        self.enabled_calls.append(("credential", enabled))
        return self.key

    async def source_enable(self, source_id, *, revision, enabled):
        self.source["manual_enabled"] = enabled
        self.source["revision"] = str(int(revision) + 1)
        self.enabled_calls.append(("source", enabled))
        return self.source

    async def notifications(self):
        return dict(self._settings)

    async def services(self):
        return {"configured": True, "items": [
            {"name": "h", "title": "Мост <harbor>", "state": "ok", "latency_ms": 5, "details": {"alive": 723, "total": 724, "ok": True}},
            {"name": "s", "title": "Поиск", "state": "down", "latency_ms": None, "details": {}},
            {"name": "r", "title": "Мост retry", "state": "degraded", "latency_ms": 9, "details": {}},
        ]}

    def _patch(self):
        return {"patch_id": str(self.patch_id), "revision": self.patch_revision, "base_check": {"state": "conflict", "files": []}, "state": self.patch_state, "summary": "функция <x>",
                "base_label": "seed:swarmdeck", "digest": "sha256:" + "ab" * 32, "additions": 5, "deletions": 1,
                "files": [{"path": "backend/a.py", "additions": 5, "deletions": 1}]}

    async def patches(self):
        return [self._patch()]

    async def patch(self, patch_id):
        return self._patch()

    async def patch_decide(self, patch_id, *, accept, revision, command_id):
        assert revision == self.patch_revision and self.patch_state == "proposed"
        self.decisions.append("accept" if accept else "reject")
        self.patch_state, self.patch_revision = ("accepted" if accept else "rejected"), str(int(revision) + 1)
        return self._patch()

    async def verify_requests(self):
        return [{"state": "completed", "created_at": "2026-10-12T10:00:00Z", "error": None, "report": {"per_source": [
            {"alias": "kimi-<k3>", "verdict": "discrepancies", "reported_model": "other"},
            {"alias": "step-5", "verdict": "resembles", "reported_model": None}]}},
            {"state": "failed", "created_at": "2026-10-11T09:00:00Z", "error": "нет ответа", "report": None}]

    async def notifications_patch(self, *, values, revision, command_id):
        assert revision == self._settings["revision"]
        self._settings.update(values, revision=str(int(revision) + 1))
        return dict(self._settings)


def app():
    backend = Backend()
    return BotApp(BotSettings(OWNER_USER, OWNER_CHAT), KEY, backend), backend


async def click(bot, reply, label):
    button = next(button for row in reply.rows for button in row if button.text == label)
    data = button.callback_data
    decode(data, key=KEY, chat_id=OWNER_CHAT)
    return await bot.handle(Incoming(1, "callback_query", OWNER_CHAT, "private", OWNER_USER), data=data)


async def test_bridge_wizard_uses_allowlist_rejects_and_deletes_secret_and_requires_panel_replacement():
    bot, backend = app()
    reply = await bot.keys_screen(OWNER_CHAT)
    reply = await click(bot, reply, "➕ Мост")
    reply = await click(bot, reply, "http://127.0.0.1:12001/v1")
    reply = await bot.handle(Incoming(2, "message", OWNER_CHAT, "private", OWNER_USER), text="local bridge")
    reply = await bot.handle(Incoming(3, "message", OWNER_CHAT, "private", OWNER_USER), text="fast")
    reply = await bot.handle(Incoming(4, "message", OWNER_CHAT, "private", OWNER_USER), text="sk-" + "live-real-looking-secret")
    assert reply.delete_input and "панели" in reply.text and backend.created_secret is None
    reply = await bot.handle(Incoming(5, "message", OWNER_CHAT, "private", OWNER_USER), text="ЗАГЛУШКА")
    assert reply.delete_input and "Предпросмотр" in reply.text and "ЗАГЛУШКА" not in bot.drafts[OWNER_CHAT].values()
    reply = await click(bot, reply, "Создать выключенным")
    assert "создан и выключен" in reply.text and backend.enabled_calls == []
    reply = await click(bot, reply, "Включить…")
    reply = await click(bot, reply, "Подтвердить включение")
    assert "замените ключ-заглушку" in reply.text and backend.enabled_calls == []
    backend.key.update(mask="beef", revision="2")  # владелец заменил заглушку в панели
    reply = await click(bot, reply, "Включить…")
    reply = await click(bot, reply, "Подтвердить включение")
    assert "проверка живости: healthy" in reply.text
    assert backend.enabled_calls == [("credential", True), ("source", True)]


async def test_notifications_screen_saves_owner_local_hours_as_utc_and_toggles_digest():
    bot, backend = app()
    reply = await bot.notifications_screen(OWNER_CHAT)
    reply = await click(bot, reply, "Настроить тихие часы")
    reply = await bot.handle(Incoming(2, "message", OWNER_CHAT, "private", OWNER_USER), text="22:00-08:00 UTC+3")
    assert backend._settings["quiet_start_utc_minute"] == 19 * 60
    assert backend._settings["quiet_end_utc_minute"] == 5 * 60
    reply = await click(bot, reply, "Переключить дайджест")
    assert backend._settings["digest_enabled"] is True
    assert "включён" in reply.text


async def test_services_screen_shows_states_escapes_titles_and_refreshes():
    bot, _ = app()
    reply = await bot.services_screen(OWNER_CHAT)
    assert "✅ Мост &lt;harbor&gt; — ключей 723 из 724" in reply.text and "❌ Поиск" in reply.text and "⚠ Мост retry" in reply.text
    refreshed = await click(bot, reply, "Обновить")
    assert refreshed.text == reply.text


async def test_verify_screen_is_read_only_shows_verdicts_escapes_names_and_refreshes():
    bot, _ = app()
    reply = await bot.verify_screen(OWNER_CHAT)
    assert "kimi-&lt;k3&gt;: есть расхождения, ответил: other" in reply.text and "step-5: похоже" in reply.text
    assert "не доказательство" in reply.text and "ошибка: нет ответа" in reply.text
    assert {button.text for row in reply.rows for button in row} == {"Обновить", "Назад", "Меню"}
    assert (await click(bot, reply, "Обновить")).text == reply.text


async def test_accepting_a_patch_needs_a_confirmation_and_never_deploys():
    bot, backend = app()
    reply = await click(bot, await bot.patches_screen(OWNER_CHAT), "🟡 функция <x>")
    assert "Ложится на текущую базу: НЕТ" in reply.text
    assert "функция &lt;x&gt;" in reply.text and "backend/a.py (+5/−1)" in reply.text and "выкладка требует отдельного согласия" in reply.text
    asked = await click(bot, reply, "Принять…")
    assert backend.decisions == [] and "Принять этот патч?" in asked.text and "не применяется и не выкладывается" in asked.text
    done = await click(bot, asked, "Да, принять")
    assert backend.decisions == ["accept"] and "Патч принят." in done.text
    assert {button.text for row in done.rows for button in row} == {"К списку", "Меню"}  # решённый патч кнопок решения не имеет


async def test_a_stale_patch_button_decides_nothing_and_a_patch_can_be_rejected():
    bot, backend = app()
    reply = await click(bot, await bot.patches_screen(OWNER_CHAT), "🟡 функция <x>")
    asked = await click(bot, reply, "Принять…")
    backend.patch_revision = "2"  # патч изменился после показа экрана
    refreshed = await click(bot, asked, "Да, принять")
    assert backend.decisions == [] and "Состояние: ждёт решения" in refreshed.text and "Принять патч" in refreshed.text  # решения нет, экран обновлён
    reply = await click(bot, await bot.patches_screen(OWNER_CHAT), "🟡 функция <x>")
    rejected = await click(bot, reply, "Отклонить")
    assert backend.decisions == ["reject"] and "Патч отклонён." in rejected.text


async def test_a_failed_deletion_of_the_owners_message_is_reported_so_a_leaked_secret_is_not_left_silently():
    import httpx

    from swarmdeck.bot.transport import BotRunner, TelegramApi
    from swarmdeck.testing.telegram import TOKEN, Telegram, message

    bot, _ = app()
    bot.drafts[OWNER_CHAT] = {"kind": "bridge", "step": "placeholder", "url": "http://127.0.0.1:12001/v1", "name": "x", "aliases": ["fast"]}
    telegram = Telegram([message(1, "sk-" + "live-real-looking-secret", message_id=77)])
    telegram.fail["deleteMessage"] = httpx.Response(400, json={"ok": False, "error_code": 400, "description": "message can't be deleted"})
    api = TelegramApi(TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(telegram.handler)))
    await BotRunner(api, bot).poll_once(poll_seconds=0)
    texts = [m["text"] for m in (*telegram.sent("sendMessage"), *telegram.sent("editMessageText"))]  # ответ правит экран навигации
    assert len(texts) == 1 and "Не удалось удалить ваше сообщение" in texts[0] and "sk-live" not in texts[0]


async def test_the_owners_text_message_is_actually_deleted_when_the_reply_asks_for_it():
    import httpx

    from swarmdeck.bot.transport import BotRunner, TelegramApi
    from swarmdeck.testing.telegram import TOKEN, Telegram, message

    bot, _ = app()
    bot.drafts[OWNER_CHAT] = {"kind": "bridge", "step": "placeholder", "url": "http://127.0.0.1:12001/v1", "name": "x", "aliases": ["fast"]}
    telegram = Telegram([message(1, "sk-" + "live-real-looking-secret", message_id=77)])
    api = TelegramApi(TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(telegram.handler)))
    await BotRunner(api, bot).poll_once(poll_seconds=0)
    assert telegram.sent("deleteMessage") == [{"chat_id": OWNER_CHAT, "message_id": 77}]
    assert all("sk-live" not in m["text"] for m in telegram.sent("sendMessage"))
