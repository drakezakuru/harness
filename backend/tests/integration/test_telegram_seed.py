import uuid

import pytest
from sqlalchemy import func, select

from swarmdeck.core.db import transaction
from swarmdeck.core.models.telegram import TelegramRegistry
from swarmdeck.core.models.telegram_runtime import TelegramSchedule
from swarmdeck.ops.telegram_seed import OWNER_CHANNELS, seed

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=91)


async def test_seed_idempotent(sessionmaker):
    assert (await seed(sessionmaker, OWNER, apply=False))["missing"] == list(OWNER_CHANNELS)
    first = await seed(sessionmaker, OWNER)
    assert len(first["created"]) == len(OWNER_CHANNELS) == 12
    assert (await seed(sessionmaker, OWNER))["created"] == []
    async with transaction(sessionmaker) as s:
        sources = await s.scalar(select(func.count()).select_from(TelegramRegistry).where(
            TelegramRegistry.owner_id == OWNER, TelegramRegistry.kind == "source", TelegramRegistry.enabled.is_(True)))
        schedules = await s.scalar(select(func.count()).select_from(TelegramSchedule).where(
            TelegramSchedule.owner_id == OWNER, TelegramSchedule.interval_seconds == 86400))
    assert sources == schedules == 12


def test_carding_channel_not_seeded():
    assert "VIP_Free_Methods" not in OWNER_CHANNELS
