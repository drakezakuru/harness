"""Бот внутри процесса: обычная сессия владельца, повторный вход после отзыва, сквозной путь «сообщение → задача» (PostgreSQL)."""

import uuid

import httpx
import pytest
from sqlalchemy import func, select

from swarmdeck.api.app import create_app
from swarmdeck.api.owner_login import CookieSessionAuthenticator
from swarmdeck.bot.access import BotSettings
from swarmdeck.bot.app import BotApp
from swarmdeck.bot.backend import HttpBackend
from swarmdeck.bot.transport import BotRunner, TelegramApi
from swarmdeck.bot.wiring import callback_key, owner_client
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task
from swarmdeck.services.owner_sessions import OwnerSessions
from swarmdeck.testing.telegram import KEY, TOKEN, Telegram, message

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=61)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
async def stack(sessionmaker):
    sessions = OwnerSessions(sessionmaker, owner_id=OWNER, csrf_key=b"c" * 32)
    app = create_app(sessionmaker, CookieSessionAuthenticator(sessions), owner_sessions=sessions)
    async with owner_client(app, sessions) as client:
        yield sessions, client


def test_callback_key_is_derived_and_differs_from_the_csrf_key():
    key = callback_key(b"c" * 32)
    assert len(key) == 32 and key != b"c" * 32 and key == callback_key(b"c" * 32) and key != callback_key(b"d" * 32)


async def test_the_bot_client_logs_in_as_the_owner_and_relogs_after_revocation(stack):
    sessions, client = stack
    backend = HttpBackend(client)
    assert (await backend.system())["paused"] is False
    assert await sessions.logout_everywhere() == 1  # владелец «вышел везде»: сессия бота отозвана
    assert (await backend.system())["paused"] is False  # следующий запрос выдал новую сессию сам


async def test_a_telegram_message_becomes_a_task_exactly_once(stack, sessionmaker):
    _, client = stack
    telegram = Telegram([message(1, "найди бесплатные кредиты", chat=9001, user=9001)])
    api = TelegramApi(TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(telegram.handler)))
    runner = BotRunner(api, BotApp(BotSettings(9001, 9001), KEY, HttpBackend(client)))
    await runner.poll_once()
    await runner.poll_once()
    async with transaction(sessionmaker) as session:
        assert await session.scalar(select(func.count()).select_from(Task)) == 1
    assert "Принято" in telegram.sent("sendMessage")[0]["text"]
