"""TG-07 (без claim): карточка находки в Telegram с кнопками решения — от уведомления до отметки в БД (PostgreSQL)."""

import os
import uuid

import httpx
import pytest
from sqlalchemy import select

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.bot.access import BotSettings
from swarmdeck.bot.app import BotApp
from swarmdeck.bot.backend import HttpBackend
from swarmdeck.bot.delivery import DeliveryWorker
from swarmdeck.bot.transport import BotRunner, TelegramApi
from swarmdeck.core.db import transaction
from swarmdeck.core.models.findings import FindingRow
from swarmdeck.services import findings, tasks
from swarmdeck.testing.telegram import KEY, OWNER_CHAT, OWNER_USER, TOKEN, Telegram

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=0xB08)
TERMS = {
    "service_id": "acme", "service_name": "Acme", "canonical_url": "https://acme.example/free", "offer_kind": "llm",
    "description": "Кредиты для новых аккаунтов", "amounts": [{"amount": "80", "unit": "usd", "period": "once"}],
    "card_requirement": "none",
}


def press(update_id, data):
    return {"update_id": update_id, "callback_query": {"id": f"cb{update_id}", "from": {"id": OWNER_USER}, "data": data, "message": {"chat": {"id": OWNER_CHAT, "type": "private"}}}}


@pytest.fixture
async def stack(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        telegram = Telegram()
        api = TelegramApi(TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(telegram.handler)))
        bot = BotApp(BotSettings(OWNER_USER, OWNER_CHAT), KEY, HttpBackend(client))
        yield telegram, BotRunner(api, bot), DeliveryWorker(sessionmaker, api, chat_id=OWNER_CHAT, owner_id=OWNER, app=bot)


async def new_finding(sessionmaker) -> str:
    async with transaction(sessionmaker) as session:
        task = await tasks.create_task(session, goal="поиск", created_by=OWNER)
    async with transaction(sessionmaker) as session:
        result = await findings.ingest_finding(
            session, owner_id=OWNER, task_id=task.task_id, draft={"terms": TERMS, "profile_ref": str(uuid.uuid4())}
        )
    return result.finding.finding_id


def buttons(telegram, index=-1):
    markup = telegram.sent("sendMessage")[index]["reply_markup"]["inline_keyboard"]
    return {b["text"]: b["callback_data"] for row in markup for b in row}


async def status_of(sessionmaker, finding_id):
    async with transaction(sessionmaker) as session:
        row = await session.scalar(select(FindingRow).where(FindingRow.finding_id == uuid.UUID(finding_id)))
        return row.status, row.favorite


async def test_a_new_finding_arrives_with_buttons_and_a_tap_records_the_owners_decision_once(stack, sessionmaker):
    telegram, runner, delivery = stack
    finding_id = await new_finding(sessionmaker)
    await delivery.tick()
    sent = telegram.sent("sendMessage")
    notice = [p for p in sent if "Находка" in p["text"]]
    assert len(notice) == 1 and "Acme" in notice[0]["text"] and "карта: неизвестно" in notice[0]["text"] and "Условия не подтверждены" in notice[0]["text"]
    tokens = buttons(telegram, sent.index(notice[0]))
    assert set(tokens) == {"✋ Беру сам", "✖ Пропустить", "⏳ Позже", "★ В избранное"}

    await runner.process(press(1, tokens["✋ Беру сам"]))
    assert (await status_of(sessionmaker, finding_id))[0] == "taken"
    reply = telegram.sent("sendMessage")[-1]
    assert "Отмечено: беру сам." in reply["text"] and "Статус: беру сам" in reply["text"]
    assert [b["text"] for row in reply["reply_markup"]["inline_keyboard"] for b in row] == ["★ В избранное"]  # решение принято: решать заново нечем

    before = len(telegram.sent("sendMessage"))
    await runner.process(press(2, tokens["✋ Беру сам"]))  # двойное нажатие той же кнопки
    assert (await status_of(sessionmaker, finding_id))[0] == "taken" and len(telegram.sent("sendMessage")) == before + 1


async def test_favorite_toggles_and_an_old_button_cannot_override_a_newer_state(stack, sessionmaker):
    telegram, runner, delivery = stack
    finding_id = await new_finding(sessionmaker)
    await delivery.tick()
    tokens = buttons(telegram, [i for i, p in enumerate(telegram.sent("sendMessage")) if "Находка" in p["text"]][0])

    await runner.process(press(1, tokens["★ В избранное"]))
    assert await status_of(sessionmaker, finding_id) == ("new", True)
    assert "★ в избранном" in telegram.sent("sendMessage")[-1]["text"]

    await runner.process(press(2, tokens["✖ Пропустить"]))  # кнопка из уведомления до смены ревизии
    assert await status_of(sessionmaker, finding_id) == ("new", True)  # устаревшая ревизия решения не записала
    assert "устарел" not in telegram.sent("sendMessage")[-1]["text"] and "Находка" in telegram.sent("sendMessage")[-1]["text"]
    fresh = buttons(telegram)
    await runner.process(press(3, fresh["✖ Пропустить"]))
    assert await status_of(sessionmaker, finding_id) == ("skip", True)


async def test_buttons_work_only_for_the_owner_in_the_private_chat(stack, sessionmaker):
    telegram, runner, delivery = stack
    finding_id = await new_finding(sessionmaker)
    await delivery.tick()
    token = buttons(telegram, [i for i, p in enumerate(telegram.sent("sendMessage")) if "Находка" in p["text"]][0])["✖ Пропустить"]
    stranger = {"update_id": 9, "callback_query": {"id": "cb9", "from": {"id": 777}, "data": token, "message": {"chat": {"id": 777, "type": "private"}}}}
    await runner.process(stranger)
    assert await status_of(sessionmaker, finding_id) == ("new", False)
    assert len(telegram.sent("answerCallbackQuery")) == 0


def callback_of(reply, fragment):
    (button,) = [b for row in reply.rows for b in row if fragment in b.text]
    return button.callback_data


async def test_the_menu_lists_tasks_findings_and_usage_and_opens_cards(stack, sessionmaker):
    from swarmdeck.bot.access import Incoming

    telegram, runner, _ = stack
    bot = runner._app
    await new_finding(sessionmaker)

    def incoming(update_id, **kw):
        return Incoming(update_id=update_id, kind=kw.pop("kind", "message"), chat_id=OWNER_CHAT, chat_type="private", user_id=OWNER_USER)

    menu = await bot.handle(incoming(1), text="/start")
    assert {b.text for row in menu.rows for b in row} >= {"📋 Задачи", "🎁 Находки", "💰 Расход", "Система", "🛑 СТОП ВСЁ"}

    tasks_screen = await bot.handle(incoming(2, kind="callback_query"), data=callback_of(menu, "Задачи"))
    assert "Задачи" in tasks_screen.text and any("в очереди" in b.text for row in tasks_screen.rows for b in row)
    task_card = await bot.handle(incoming(3, kind="callback_query"), data=callback_of(tasks_screen, "в очереди"))
    assert "Состояние" in task_card.text

    menu = await bot.handle(incoming(4), text="/menu")
    findings_screen = await bot.handle(incoming(5, kind="callback_query"), data=callback_of(menu, "Находки"))
    assert "Новые находки" in findings_screen.text
    card = await bot.handle(incoming(6, kind="callback_query"), data=callback_of(findings_screen, "Acme"))
    assert "Acme" in card.text and callback_of(card, "Беру сам")

    menu = await bot.handle(incoming(7), text="/menu")
    usage = await bot.handle(incoming(8, kind="callback_query"), data=callback_of(menu, "Расход"))
    assert "За сутки: запросов 0" in usage.text and "За 7 дней: запросов 0" in usage.text

    menu = await bot.handle(incoming(9), text="/menu")
    setup = await bot.handle(incoming(10, kind="callback_query"), data=callback_of(menu, "Настройка"))
    assert "Осталось: 7 из 7." in setup.text and "⬜ Ключ провайдера подключён и включён" in setup.text
    menu = await bot.handle(incoming(11), text="/menu")
    system = await bot.handle(incoming(12, kind="callback_query"), data=callback_of(menu, "Система"))
    assert "Система работает." in system.text


async def test_a_profile_can_be_started_from_the_bot_once_and_a_stale_button_refreshes_the_list(stack, sessionmaker):
    from sqlalchemy import func

    from swarmdeck.bot.access import Incoming
    from swarmdeck.core.models.core import Task
    from swarmdeck.services import profiles

    telegram, runner, _ = stack
    bot = runner._app
    async with transaction(sessionmaker) as session:
        await profiles.create_profile(session, {"name": "LLM-кредиты", "categories": ["llm"], "schedule": None})

    def incoming(update_id, kind="callback_query"):
        return Incoming(update_id=update_id, kind=kind, chat_id=OWNER_CHAT, chat_type="private", user_id=OWNER_USER)

    menu = await bot.handle(incoming(1, "message"), text="/start")
    screen = await bot.handle(incoming(2), data=callback_of(menu, "Обходы"))
    assert "Обходы" in screen.text
    token = callback_of(screen, "LLM-кредиты")

    started = await bot.handle(incoming(3), data=token)
    assert "Обход поставлен в очередь" in started.text and "finder" in started.text
    again = await bot.handle(incoming(4), data=token)  # двойное нажатие той же кнопки
    assert again.text == started.text
    async with transaction(sessionmaker) as session:
        assert await session.scalar(select(func.count()).select_from(Task)) == 1

    async with transaction(sessionmaker) as session:
        other = await profiles.create_profile(session, {"name": "Хостинг", "categories": ["hosting"], "schedule": None})
    menu = await bot.handle(incoming(5, "message"), text="/menu")
    screen = await bot.handle(incoming(6), data=callback_of(menu, "Обходы"))
    stale_token = callback_of(screen, "Хостинг")
    async with transaction(sessionmaker) as session:  # профиль изменили после показа списка: ревизия кнопки устарела
        await profiles.update_profile(session, other.profile_id, expected_revision="1", patch={"free_text": "иначе"})
    stale = await bot.handle(incoming(7), data=stale_token)
    assert "устарел" not in stale.text and "Обходы" in stale.text
    async with transaction(sessionmaker) as session:
        assert await session.scalar(select(func.count()).select_from(Task)) == 1  # устаревшая кнопка второй обход не создала


async def test_keys_screen_toggles_a_key_once_and_a_stale_button_only_refreshes(stack, sessionmaker, owner_sessionmaker):
    from sqlalchemy import text

    from swarmdeck.bot.access import Incoming
    from swarmdeck.core.crypto import CryptoKeyRing, SecretValue
    from swarmdeck.services.credentials import ingest_credential

    telegram, runner, _ = stack
    bot = runner._app
    secret = "synthetic-" + os.urandom(12).hex()
    async with transaction(sessionmaker) as session:
        key = await ingest_credential(
            session, provider="acme", kind="api_key", label="synthetic", secret=SecretValue(secret),
            master_keys=CryptoKeyRing({1: os.urandom(32)}, 1), hmac_key=os.urandom(32), actor_id=str(OWNER), owner_authorized=True,
        )

    def incoming(update_id, kind="callback_query"):
        return Incoming(update_id=update_id, kind=kind, chat_id=OWNER_CHAT, chat_type="private", user_id=OWNER_USER)

    async def enabled():
        async with transaction(owner_sessionmaker) as session:
            return (await session.execute(text("SELECT manual_enabled FROM credentials WHERE credential_id = :i"), {"i": key.credential_id})).scalar_one()

    menu = await bot.handle(incoming(1, "message"), text="/menu")
    screen = await bot.handle(incoming(2), data=callback_of(menu, "Ключи"))
    assert "acme" in screen.text and "выключен" in screen.text and secret not in screen.text and not await enabled()
    token = callback_of(screen, "Включить acme")

    done = await bot.handle(incoming(3), data=token)
    assert await enabled() and "Ключ включён." in done.text and "включён, " in done.text
    again = await bot.handle(incoming(3), data=token)  # то же нажатие повторно: прежний ответ, второго переключения нет
    assert again.text == done.text and await enabled()

    off = await bot.handle(incoming(4), data=callback_of(done, "Выключить acme"))
    assert not await enabled() and "Ключ выключен." in off.text
    async with transaction(owner_sessionmaker) as session:  # ключ изменился в панели, пока экран в чате был открыт
        await session.execute(text("UPDATE credentials SET revision = revision + 1 WHERE credential_id = :i"), {"i": key.credential_id})
    stale = await bot.handle(incoming(5), data=callback_of(off, "Включить acme"))
    assert "устарел" not in stale.text and "Ключи" in stale.text and not await enabled()  # старая ревизия: экран обновлён, ключ не включён
