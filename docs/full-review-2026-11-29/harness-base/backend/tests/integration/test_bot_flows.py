"""Бот поверх настоящего API на PostgreSQL (AC08-01/03/04/06, СТОП с одним подтверждением): без сети и без Telegram."""

import base64
import uuid
from datetime import date

import httpx
import pytest
from sqlalchemy import func, select

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.bot import callbacks as cb
from swarmdeck.bot.access import BotSettings, Incoming
from swarmdeck.bot.app import REFUSAL, BotApp
from swarmdeck.bot.backend import HttpBackend
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task
from swarmdeck.core.models.stop import StopBarrier

pytestmark = pytest.mark.pg

OWNER_USER, OWNER_CHAT = 9001, 9001
KEY = b"synthetic-bot-signing-key-0123456789"
SETTINGS = BotSettings(owner_user_id=OWNER_USER, owner_chat_id=OWNER_CHAT)
BACKEND_OWNER = uuid.UUID(int=0xB07)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


class Spy:
    """Счётчик обращений к бэкенду: чужие и подделки не должны доходить до него вовсе."""

    def __init__(self, inner):
        self.inner, self.calls = inner, []

    def __getattr__(self, name):
        target = getattr(self.inner, name)

        async def wrapped(*args, **kwargs):
            self.calls.append(name)
            return await target(*args, **kwargs)

        return wrapped


@pytest.fixture
async def stack(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(BACKEND_OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        spy = Spy(HttpBackend(client))
        yield BotApp(SETTINGS, KEY, spy), spy, client


def incoming(update_id=1, kind="message", **kw) -> Incoming:
    values = {"update_id": update_id, "kind": kind, "chat_id": OWNER_CHAT, "chat_type": "private", "user_id": OWNER_USER}
    values.update(kw)
    return Incoming(**values)


def buttons(reply):
    return [button for row in reply.rows for button in row]


def find(reply, fragment):
    (button,) = [b for b in buttons(reply) if fragment in b.text]
    return button.callback_data


async def tasks_in_db(sessionmaker) -> int:
    async with transaction(sessionmaker) as session:
        return (await session.execute(select(func.count()).select_from(Task))).scalar_one()


async def press(bot, data, update_id=100):
    return await bot.handle(incoming(update_id, kind="callback_query"), data=data)


async def test_strangers_get_silence_groups_get_a_refusal_and_nothing_reaches_the_backend(stack):
    bot, spy, _ = stack
    day = date(2026, 10, 9)
    for who in (incoming(user_id=1, chat_id=1), incoming(sender_chat_id=-5), incoming(kind="channel_post", chat_type="channel"),
                incoming(kind="edited_message"), incoming(is_bot=True)):
        reply = await bot.handle(who, text="привет", today=day)
        assert reply.silent and reply.text == ""
    group = await bot.handle(incoming(chat_type="supergroup", chat_id=-100, user_id=OWNER_USER), text="/start")
    assert not group.silent and "Здесь команды не принимаются" in group.text and group.text == REFUSAL
    assert spy.calls == [] and bot.strangers.counts == {day: 5}


async def test_the_owner_gets_a_menu_whose_buttons_fit_the_telegram_limit(stack):
    bot, spy, _ = stack
    menu = await bot.handle(incoming(), text="/start")
    # 11 = прежние 9 + «💬 Сессии» и «✅ Разрешения» (шаг 2b)
    assert "swarmdeck" in menu.text and len(buttons(menu)) == 11
    assert all(len(b.callback_data.encode()) <= 64 for b in buttons(menu)) and spy.calls == []


async def test_a_message_creates_one_task_even_if_the_update_is_delivered_twice_and_text_is_escaped(stack, sessionmaker):
    bot, _, _ = stack
    first = await bot.handle(incoming(update_id=500), text="<b>собрать</b> & проверить")
    again = await bot.handle(incoming(update_id=500), text="<b>собрать</b> & проверить")  # повторная доставка
    assert await tasks_in_db(sessionmaker) == 1  # AC08-03: одно доменное изменение
    assert first.text.splitlines()[1] == again.text.splitlines()[1]  # та же карточка
    assert "<b>собрать</b>" not in first.text and "&lt;b&gt;собрать&lt;/b&gt; &amp; проверить" in first.text
    assert "в очереди" in first.text

    await bot.handle(incoming(update_id=501), text="вторая")
    assert await tasks_in_db(sessionmaker) == 2


async def test_over_long_goals_are_refused_before_the_backend(stack, sessionmaker):
    bot, spy, _ = stack
    reply = await bot.handle(incoming(update_id=7), text="я" * 3600)
    assert "Слишком длинное" in reply.text and spy.calls == [] and await tasks_in_db(sessionmaker) == 0


async def test_pause_resume_cancel_and_retry_work_and_a_double_press_is_one_command(stack, sessionmaker):
    bot, spy, _ = stack
    card = await bot.handle(incoming(update_id=10), text="задача")
    pause_token = find(card, "Пауза")

    paused = await press(bot, pause_token, 11)
    assert "на паузе" in paused.text and "Поставлено на паузу" in paused.text
    before = len(spy.calls)
    again = await press(bot, pause_token, 12)  # AC08-04: другой callback_query, та же кнопка
    assert again is paused and len(spy.calls) == before  # прежний результат без обращения к бэкенду

    resumed = await press(bot, find(paused, "Возобновить"), 13)
    assert "в очереди" in resumed.text and "Возобновлено" in resumed.text
    cancelled = await press(bot, find(resumed, "Отменить"), 14)
    assert "отменена" in cancelled.text and "Отменено" in cancelled.text
    retried = await press(bot, find(cancelled, "Повторить"), 15)
    assert "Создана новая задача" in retried.text and await tasks_in_db(sessionmaker) == 2


async def test_a_stale_screen_executes_nothing_and_shows_the_current_menu(stack, sessionmaker):
    bot, spy, client = stack
    card = await bot.handle(incoming(update_id=20), text="задача")
    cancel_old = find(card, "Отменить")
    newer = await press(bot, find(card, "Меню"), 21)  # открыт другой экран
    assert "swarmdeck" in newer.text
    calls = len(spy.calls)
    stale = await press(bot, cancel_old, 22)
    assert "устарел" not in stale.text and "swarmdeck" in stale.text and len(spy.calls) == calls  # AC08-06: без побочного эффекта
    async with transaction(sessionmaker) as session:
        assert (await session.scalar(select(Task.state))) == "queued"


async def test_a_changed_task_revision_refuses_the_old_button_and_refreshes_the_card(stack, sessionmaker):
    bot, _, client = stack
    card = await bot.handle(incoming(update_id=30), text="задача")
    task_id = card.text.split("</b> ")[1].split(" ")[0]
    async with transaction(sessionmaker) as session:
        task_uuid = (await session.scalar(select(Task.id)))
    pause = await client.post(
        f"/api/tasks/{task_uuid}/pause",
        json={"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": "1", "payload": {"reason": "снаружи"}},
    )
    assert pause.status_code == 200 and task_id
    refreshed = await press(bot, find(card, "Отменить"), 31)  # кнопка «Отменить» собрана для ревизии 1
    assert "устарел" not in refreshed.text and "на паузе" in refreshed.text
    async with transaction(sessionmaker) as session:
        assert (await session.scalar(select(Task.state))) == "paused"  # отмены не произошло


async def test_stop_needs_one_short_confirmation_and_a_double_confirm_is_one_barrier(stack, sessionmaker):
    bot, _, client = stack
    menu = await bot.handle(incoming(update_id=40), text="/start")
    ask = await press(bot, find(menu, "СТОП ВСЁ"), 41)
    assert "Остановить всё?" in ask.text and [b.text for b in buttons(ask)] == ["Да, остановить всё", "Нет"]
    async with transaction(sessionmaker) as session:
        assert (await session.scalar(select(func.count()).select_from(StopBarrier))) == 0  # до подтверждения ничего не остановлено

    confirm = find(ask, "Да, остановить")
    done = await press(bot, confirm, 42)
    assert "Остановка запрошена" in done.text and "СТОП:" in done.text
    assert (await press(bot, confirm, 43)) is done  # повтор «Да» — тот же результат
    async with transaction(sessionmaker) as session:
        assert (await session.scalar(select(func.count()).select_from(StopBarrier))) == 1
    assert (await client.get("/api/system")).json()["data"]["stop_barrier"] is not None
    assert not [b for b in buttons(done) if "Снять" in b.text]  # пока не подтверждено, снять СТОП нельзя


async def test_an_expired_stop_confirmation_does_nothing(stack, sessionmaker):
    bot, spy, _ = stack
    menu = await bot.handle(incoming(update_id=50), text="/start")
    ask = await press(bot, find(menu, "СТОП ВСЁ"), 51)
    active = bot.active_menu[OWNER_CHAT]
    old = cb.encode(
        cb.Callback(cb.Action.system_stop_confirm, active, 0, cb.expiry(1, now=0)), key=KEY, chat_id=OWNER_CHAT
    )  # срок вышел давно
    calls = len(spy.calls)
    reply = await press(bot, old, 52)
    assert "устарел" not in reply.text and len(spy.calls) == calls
    async with transaction(sessionmaker) as session:
        assert (await session.scalar(select(func.count()).select_from(StopBarrier))) == 0
    assert "Да, остановить всё" in [b.text for b in buttons(ask)]  # сама кнопка была выдана нормально


async def test_forged_or_foreign_buttons_are_ignored_silently(stack):
    bot, spy, _ = stack
    menu = await bot.handle(incoming(update_id=60), text="/start")
    good = find(menu, "СТОП ВСЁ")
    raw = bytearray(base64.urlsafe_b64decode(good + "="))
    raw[3] ^= 1
    forged = base64.urlsafe_b64encode(bytes(raw)).rstrip(b"=").decode()
    foreign = cb.encode(cb.Callback(cb.Action.system_stop_confirm), key=KEY, chat_id=OWNER_CHAT + 1)
    wrong_key = cb.encode(cb.Callback(cb.Action.system_stop_confirm), key=b"another-key-another-key-another!!", chat_id=OWNER_CHAT)
    for data in (forged, foreign, wrong_key, "мусор", ""):
        assert (await press(bot, data, 61)).silent
    assert spy.calls == []
    stranger = await bot.handle(incoming(update_id=62, kind="callback_query", user_id=1, chat_id=1), data=good)
    assert stranger.silent and spy.calls == []


async def test_a_key_pasted_as_a_task_goal_creates_nothing_and_is_never_echoed(stack, sessionmaker):
    bot, spy, _ = stack
    key = "sk-" + "A1b2C3d4" * 6  # синтетический ключ
    reply = await bot.handle(incoming(update_id=9100), text=f"проверь сервис, вот мой ключ {key}")
    assert key not in reply.text and spy.calls == [] and await tasks_in_db(sessionmaker) == 0
    assert reply.delete_input
