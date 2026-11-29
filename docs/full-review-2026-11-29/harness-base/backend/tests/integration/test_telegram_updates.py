"""Durable per-bot update cursor commits together with handling."""

import pytest

from swarmdeck.core.db import transaction
from swarmdeck.services import collectors
from swarmdeck.services.telegram_updates import BotUpdateConsumer
from tests.integration.test_telegram_integration import OWNER
from tests.integration.test_telegram_worker import ready_effect

pytestmark = pytest.mark.pg


class Updates:
    async def call(self, credential_id, method, payload):
        assert method == "getUpdates"
        return {"result": [{"update_id": 10, "message": {"text": "Synthetic"}}]}

    async def aclose(self):
        pass


class Handler:
    def __init__(self):
        self.seen = []

    async def handle(self, session, owner_id, bot_id, update):
        self.seen.append(update["update_id"])


async def test_update_consumer_has_stable_ack_cursor(sessionmaker):
    bot, _ = await ready_effect(sessionmaker)
    handler = Handler()
    consumer = BotUpdateConsumer(sessionmaker, Updates(), handler)
    assert (await consumer.poll(OWNER, bot.id))["processed"] == 1
    assert (await consumer.poll(OWNER, bot.id))["processed"] == 0
    assert handler.seen == [10]
    async with transaction(sessionmaker) as session:
        assert (
            await collectors.check_source(session, "telegram-bot:" + str(bot.id))
        ).cursor == "11"
