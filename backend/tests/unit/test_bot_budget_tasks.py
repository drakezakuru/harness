"""Пошаговые формы лимита и новой задачи: подставной backend, без сети."""

import json
import uuid

import httpx

from swarmdeck.bot.access import BotSettings, Incoming
from swarmdeck.bot.app import BotApp
from swarmdeck.bot.backend import BackendError, HttpBackend
from swarmdeck.testing.telegram import KEY, OWNER_CHAT, OWNER_USER


class Backend:
    def __init__(self):
        self.policy = {"scope": "paid_global", "revision": "7", "limit": "200", "enabled": True, "configured": True}
        self.patches = []
        self.created = []
        self.claim_setting = {"mode": "auto", "revision": "3"}
        self.claim_patches = []
        self.credential_items = []
        self.source_items = []

    async def budget(self):
        return {"scopes": [{"policy": self.policy}], "uncertain": []}

    async def system(self):
        return {"paused": False, "stop_barrier": None, "revision": "1"}

    async def jobs(self):
        return []

    async def budget_patch(self, **values):
        self.patches.append(values)
        self.policy = {**self.policy, "revision": str(int(self.policy["revision"]) + 1),
                       "limit": values["limit_usd"], "enabled": values["enabled"],
                       "configured": values["limit_usd"] is not None}
        return self.policy

    async def usage(self, period):
        totals = {"llm_requests": 0, "known_cost_usd": "0", "unknown_cost_count": 0, "tokens_in": 0, "tokens_out": 0}
        return {"totals": totals, "by_model": []}

    async def claim_trust(self):
        return self.claim_setting

    async def claim_trust_patch(self, *, mode, revision, command_id):
        if revision != self.claim_setting["revision"]:
            raise BackendError("stale_revision", 409)
        self.claim_patches.append({"mode": mode, "revision": revision, "command_id": command_id})
        self.claim_setting = {"mode": mode, "revision": str(int(revision) + 1)}
        return self.claim_setting

    async def credentials(self):
        return self.credential_items

    async def sources(self):
        return self.source_items

    async def create_task(self, goal, command_id, *, role, important):
        result = {"task_id": str(uuid.uuid4()), "state": "queued", "role": role, "important": important}
        self.created.append((goal, role, important, command_id))
        return result


def incoming(update_id, kind="message"):
    return Incoming(update_id, kind, OWNER_CHAT, "private", OWNER_USER)


async def press(app, button, update_id):
    return await app.handle(incoming(update_id, "callback_query"), data=button.callback_data)


def button(reply, label):
    return next(item for row in reply.rows for item in row if item.text == label)


def app_for(backend=None):
    backend = backend or Backend()
    return BotApp(BotSettings(OWNER_USER, OWNER_CHAT), KEY, backend), backend


async def test_budget_amount_is_validated_then_confirmed_with_overview_revision():
    app, backend = app_for()
    usage = await app.usage_screen(OWNER_CHAT)
    screen = await press(app, button(usage, "Лимит"), 1)
    assert "paid_global: $200 USD, включён" in screen.text
    await press(app, button(screen, "Изменить сумму"), 2)
    invalid = await app.handle(incoming(3), text="12 dollars")
    assert "Введите неотрицательную сумму USD числом" in invalid.text and backend.patches == []
    preview = await app.handle(incoming(4), text="25.50")
    assert "Сумма: $25.50 USD" in preview.text and "Состояние: включён" in preview.text
    amount_prompt = await press(app, button(preview, "Назад"), 5)
    assert "Сейчас: $25.50 USD" in amount_prompt.text
    preview = await app.handle(incoming(6), text="30")
    saved = await press(app, button(preview, "Подтвердить"), 7)
    assert len(backend.patches) == 1
    assert backend.patches[0]["limit_usd"] == "30" and backend.patches[0]["enabled"] is True
    assert backend.patches[0]["revision"] == "7"
    assert "Лимит сохранён" in saved.text


async def test_budget_toggle_requires_confirmation_and_old_screen_callback_has_no_effect():
    app, backend = app_for()
    overview = await app.budget_screen(OWNER_CHAT)
    enable = await press(app, button(overview, "Выключить"), 10)
    assert "Состояние: выключен" in enable.text and backend.patches == []
    toggled = await press(app, button(enable, "Включить"), 11)
    assert "Состояние: включён" in toggled.text and backend.patches == []
    await press(app, button(toggled, "Подтвердить"), 12)
    assert len(backend.patches) == 1 and backend.patches[0]["enabled"] is True

    stale_app, stale_backend = app_for()
    old_preview = await press(stale_app, button(await stale_app.budget_screen(OWNER_CHAT), "Выключить"), 13)
    stale_app.main_menu(OWNER_CHAT)
    stale = await press(stale_app, button(old_preview, "Подтвердить"), 14)
    assert "устарел" not in stale.text and stale_backend.patches == []


async def test_disabling_budget_is_also_an_explicit_confirmed_change():
    app, backend = app_for()
    overview = await app.budget_screen(OWNER_CHAT)
    preview = await press(app, button(overview, "Выключить"), 14)
    assert "Состояние: выключен" in preview.text and backend.patches == []
    await press(app, button(preview, "Подтвердить"), 15)
    assert len(backend.patches) == 1 and backend.patches[0]["enabled"] is False


async def test_task_wizard_previews_role_and_importance_and_only_launches_on_confirmation():
    app, backend = app_for()
    menu = app.main_menu(OWNER_CHAT)
    await press(app, button(menu, "➕ Новая задача"), 20)
    roles = await app.handle(incoming(21), text="Собрать справку")
    assert "Выберите роль" in roles.text and backend.created == []
    important = await press(app, button(roles, "Кодер"), 22)
    preview = await press(app, button(important, "Да"), 23)
    assert "Роль: кодер" in preview.text and "Важная: да" in preview.text
    assert "Собрать справку" in preview.text and backend.created == []
    await press(app, button(preview, "Изменить цель"), 24)
    roles = await app.handle(incoming(25), text="Проверить документацию")
    important = await press(app, button(roles, "Браузерщик"), 26)
    preview = await press(app, button(important, "Нет"), 27)
    assert "Проверить документацию" in preview.text and "Роль: браузерщик" in preview.text
    assert "Важная: нет" in preview.text
    accepted = await press(app, button(preview, "Запустить"), 28)
    assert len(backend.created) == 1
    goal, role, important, _ = backend.created[0]
    assert (goal, role, important) == ("Проверить документацию", "browser", False)
    assert "Принято, №" in accepted.text and "статус: в очереди" in accepted.text
    assert "запущ" not in accepted.text.lower()


async def test_task_defaults_to_researcher_and_stale_role_button_cannot_launch():
    app, backend = app_for()
    menu = app.main_menu(OWNER_CHAT)
    await press(app, button(menu, "➕ Новая задача"), 29)
    roles = await app.handle(incoming(30), text="Проверить гипотезу")
    assert "по умолчанию" in button(roles, "Исследователь (по умолчанию)").text
    latest = app.main_menu(OWNER_CHAT)
    stale = await press(app, button(roles, "Кодер"), 31)
    assert "устарел" not in stale.text and "swarmdeck" in stale.text and backend.created == []
    button(latest, "➕ Новая задача")


async def test_claim_trust_change_requires_confirmation_and_shows_card_rule():
    app, backend = app_for()
    system = await app.system_screen(OWNER_CHAT)
    assert button(system, "Доверие к claim") and button(system, "Модели")
    screen = await press(app, button(system, "Доверие к claim"), 40)
    assert "Режим: <b>авто</b>" in screen.text
    # канон 2026-10-15: claim автоматический, включая офферы с картой и капчей
    assert "включая офферы с картой и капчей" in screen.text
    preview = await press(app, button(screen, "Включить подтверждение"), 41)
    assert "смену режима claim" in preview.text and backend.claim_patches == []
    saved = await press(app, button(preview, "Подтвердить"), 42)
    assert backend.claim_patches[0]["mode"] == "confirm"
    assert backend.claim_patches[0]["revision"] == "3"
    assert "Режим: <b>подтверждение</b>" in saved.text


async def test_claim_trust_stale_confirmation_does_not_patch():
    app, backend = app_for()
    screen = await app.claim_trust_screen(OWNER_CHAT)
    preview = await press(app, button(screen, "Включить подтверждение"), 43)
    backend.claim_setting = {"mode": "confirm", "revision": "4"}
    stale = await press(app, button(preview, "Подтвердить"), 44)
    assert "Режим: <b>подтверждение</b>" in stale.text and backend.claim_patches == []


async def test_models_screen_lists_alias_source_health_read_only():
    app, backend = app_for()
    source_id, unavailable_id = str(uuid.uuid4()), str(uuid.uuid4())
    backend.credential_items = [
        {"credential_id": str(uuid.uuid4()), "source_ids": [source_id], "technical_health": "healthy", "manual_enabled": True},
        {"credential_id": str(uuid.uuid4()), "source_ids": [unavailable_id], "technical_health": "healthy", "manual_enabled": True},
    ]
    backend.source_items = [
        {"source_id": source_id, "model_aliases": ["fast"], "technical_health": "healthy", "manual_enabled": True, "breaker": "closed"},
        {"source_id": unavailable_id, "model_aliases": ["offline"], "technical_health": "dead", "manual_enabled": True, "breaker": "open"},
    ]
    screen = await app.models_screen(OWNER_CHAT)
    assert "<code>fast</code>" in screen.text and "источник работает" in screen.text and "доступен" in screen.text
    assert "<code>offline</code>" in screen.text and "источник не принят провайдером" in screen.text
    assert "не доступен" in screen.text and backend.claim_patches == [] and backend.patches == []


async def test_http_backend_sends_budget_revision_and_task_options_in_wire_envelopes():
    calls = []

    def handler(request):
        calls.append(request)
        if request.method == "PATCH":
            return httpx.Response(200, json={"result": {"revision": "8"}})
        return httpx.Response(201, json={"result": {"task_id": str(uuid.uuid4()), "state": "queued"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://backend") as client:
        backend = HttpBackend(client)
        command = uuid.uuid4()
        await backend.budget_patch(limit_usd="2.50", enabled=False, revision="7", command_id=command)
        await backend.create_task("goal", command, role="finder", important=True)
    budget, task = (json.loads(request.content) for request in calls)
    assert calls[0].url.path == "/api/budget/paid_global"
    assert budget["expected_revision"] == "7" and budget["command_id"] == str(command)
    assert budget["payload"] == {"limit_usd": "2.50", "enabled": False}
    assert task["expected_revision"] is None
    assert task["payload"]["role"] == "finder" and task["payload"]["important"] is True


async def test_http_backend_reads_and_patches_claim_trust_with_revision_envelope():
    calls = []

    def handler(request):
        calls.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"schema_version": "0.2", "mode": "auto", "revision": "3", "updated_at": "now"})
        return httpx.Response(200, json={"result": {"mode": "confirm", "revision": "4", "updated_at": "now"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://backend") as client:
        backend = HttpBackend(client)
        setting = await backend.claim_trust()
        command = uuid.uuid4()
        await backend.claim_trust_patch(mode="confirm", revision=setting["revision"], command_id=command)
    envelope = json.loads(calls[1].content)
    assert calls[0].url.path == calls[1].url.path == "/api/settings/claim-trust"
    assert calls[0].method == "GET" and calls[1].method == "PATCH"
    assert envelope["schema_version"] == "0.2" and envelope["expected_revision"] == "3"
    assert envelope["command_id"] == str(command) and envelope["payload"] == {"mode": "confirm"}


async def test_recruit_command_skips_the_role_step_and_launches_a_recruiter_task():
    app, backend = app_for()
    prompt = await app.handle(incoming(40), text="/recruit")
    assert "до 6 исполнителям" in prompt.text and backend.created == []
    important = await app.handle(incoming(41), text="Собрать условия трёх хостингов")
    assert "Важная задача" in important.text
    preview = await press(app, button(important, "Нет"), 42)
    assert "Роль: рекрутер" in preview.text and backend.created == []
    await press(app, button(preview, "Запустить"), 43)
    assert [(g, r) for g, r, _, _ in backend.created] == [("Собрать условия трёх хостингов", "recruiter")]


async def test_role_step_offers_the_recruiter_button():
    app, backend = app_for()
    menu = app.main_menu(OWNER_CHAT)
    await press(app, button(menu, "➕ Новая задача"), 50)
    roles = await app.handle(incoming(51), text="Сырая задача")
    important = await press(app, button(roles, "Рекрутер (раздаст до 6)"), 52)
    preview = await press(app, button(important, "Нет"), 53)
    assert "Роль: рекрутер" in preview.text
