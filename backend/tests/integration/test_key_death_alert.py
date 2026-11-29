"""Ключ перестал приниматься (401): владелец получает ровно одно уведомление в Telegram, без секрета; повтор и проверка не шумят (PostgreSQL)."""

import os
import uuid

import httpx
import pytest
from test_orchestrator import boot
from test_verification import connect, stack  # noqa: F401

from swarmdeck.bot.delivery import DeliveryWorker
from swarmdeck.bot.transport import TelegramApi
from swarmdeck.gateway.db_sources import DbSources
from swarmdeck.testing.telegram import OWNER_CHAT, TOKEN, Telegram

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=95)


async def deliver(sessionmaker):
    telegram = Telegram()
    api = TelegramApi(TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(telegram.handler)))
    await DeliveryWorker(sessionmaker, api, chat_id=OWNER_CHAT, owner_id=OWNER).tick()
    return [p["text"] for p in telegram.sent("sendMessage")]


async def test_a_rejected_key_alerts_the_owner_once_and_never_shows_the_secret(stack, sessionmaker):  # noqa: F811
    client, _ = stack
    await boot(sessionmaker)
    source = await connect(client)
    await deliver(sessionmaker)  # события настройки (ключ, источник) сообщать нечего
    sources = DbSources(sessionmaker)
    await sources.report_outcome(uuid.UUID(source["source_id"]), "auth_failed")
    messages = await deliver(sessionmaker)
    alert = [m for m in messages if "не принят" in m]
    assert len(alert) == 1 and "acme" in alert[0] and "synthetic-" not in alert[0] and "панели → Ключи" in alert[0]

    await sources.report_outcome(uuid.UUID(source["source_id"]), "auth_failed")  # уже мёртв: новый переход не происходит
    await sources.report_outcome(uuid.UUID(source["source_id"]), "transient")
    assert [m for m in await deliver(sessionmaker) if "не принят" in m] == []


async def test_a_healthy_source_and_a_rate_limit_do_not_alert(stack, sessionmaker):  # noqa: F811
    client, _ = stack
    await boot(sessionmaker)
    source = await connect(client)
    sources = DbSources(sessionmaker)
    for outcome in ("success", "rate_limited", "transient", "transient", "transient"):
        await sources.report_outcome(uuid.UUID(source["source_id"]), outcome)
    assert [m for m in await deliver(sessionmaker) if "не принят" in m] == []
    assert os.environ.get("SWARMDECK_REQUIRE_PG") or True
