"""ops.telegram_digest.run: выбор постов включённых источников владельца, окно, лимит, постановка задачи."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task
from swarmdeck.core.models.telegram import TelegramMessage, TelegramRegistry
from swarmdeck.ops import telegram_digest as ops
from swarmdeck.services.telegram_digest import GOAL_TEMPLATE
from tests.integration.test_telegram_integration import OWNER, fixture_route

pytestmark = pytest.mark.pg

ON_TOPIC = "Бесплатные кредиты OpenAI на старт: https://example.com/credits"
NOW = datetime.now(UTC)


async def add_source(sm, bot, label, *, enabled, owner=OWNER, posts=()):
    async with transaction(sm) as session:
        source = TelegramRegistry(
            id=uuid.uuid4(), owner_id=owner, kind="source", label=label, parent_id=bot.id,
            remote_id=f"-100{uuid.uuid4().int % 10**6}", enabled=enabled,
        )
        session.add(source)
        await session.flush()
        for number, (body, age_hours) in enumerate(posts, 1):
            session.add(TelegramMessage(
                id=uuid.uuid4(), source_id=source.id, remote_id=str(number), content_hash=f"h{uuid.uuid4()}",
                body=body, metrics={}, observed_at=NOW - timedelta(hours=age_hours),
            ))
    return source


async def task_count(sm):
    async with sm() as session:
        return await session.scalar(select(func.count()).select_from(Task))


async def test_digest_reads_only_enabled_sources_of_the_owner(sessionmaker):
    bot, _ = await fixture_route(sessionmaker)
    await add_source(sessionmaker, bot, "Каналия", enabled=True, posts=[(ON_TOPIC, 1), ("погода сегодня хорошая", 2), ("cvv live cards дёшево", 3)])
    await add_source(sessionmaker, bot, "Выключен", enabled=False, posts=[("Бесплатные кредиты Gemini https://example.com/off", 1)])
    await add_source(sessionmaker, bot, "Чужой", enabled=True, owner=uuid.uuid4(), posts=[("Бесплатные кредиты Claude https://example.com/foreign", 1)])

    result = await ops.run(sessionmaker, OWNER, limit=100, create=False)

    # канон 2026-10-15: пост про карты тоже собирается; отбрасывается только «погода»
    assert result["stats"]["seen"] == 3 and result["stats"]["kept"] == 2
    assert result["stats"]["dropped_card"] == 0 and result["stats"]["off_topic"] == 1
    assert "example.com/credits" in result["digest"] and "Каналия" in result["digest"]
    assert "example.com/off" not in result["digest"] and "example.com/foreign" not in result["digest"]
    assert "task_id" not in result and await task_count(sessionmaker) == 0


async def test_since_hours_and_limit_cut_the_selection(sessionmaker):
    bot, _ = await fixture_route(sessionmaker)
    await add_source(sessionmaker, bot, "Каналия", enabled=True, posts=[
        (ON_TOPIC, 1), ("Free API credits Groq https://example.com/old", 10), ("Free API credits Mistral https://example.com/older", 20),
    ])
    recent = await ops.run(sessionmaker, OWNER, limit=100, create=False, since_hours=2)
    assert recent["stats"]["seen"] == 1 and "example.com/old" not in recent["digest"]
    limited = await ops.run(sessionmaker, OWNER, limit=2, create=False)
    assert limited["stats"]["seen"] == 2 and "example.com/older" not in limited["digest"]


async def test_create_task_puts_digest_into_finder_goal_only_when_nonempty(sessionmaker):
    bot, _ = await fixture_route(sessionmaker)
    empty = await ops.run(sessionmaker, OWNER, limit=10, create=True)
    assert empty["digest"] == "" and "task_id" not in empty and await task_count(sessionmaker) == 0

    await add_source(sessionmaker, bot, "Каналия", enabled=True, posts=[(ON_TOPIC, 1)])
    created = await ops.run(sessionmaker, OWNER, limit=10, create=True)
    async with sessionmaker() as session:
        task = await session.get(Task, uuid.UUID(str(created["task_id"])))
    assert task.role == "finder" and task.goal.startswith(GOAL_TEMPLATE) and "example.com/credits" in task.goal


async def test_the_result_has_the_filtered_share_for_every_enabled_channel(sessionmaker):
    bot, _ = await fixture_route(sessionmaker)
    await add_source(sessionmaker, bot, "Шумный", enabled=True, posts=[("погода", 1), ("анекдот", 2), (ON_TOPIC, 3)])
    await add_source(sessionmaker, bot, "Чистый", enabled=True, posts=[("Free API credits Groq https://example.com/g", 1)])
    await add_source(sessionmaker, bot, "Выключен", enabled=False, posts=[("погода", 1)])
    result = await ops.run(sessionmaker, OWNER, limit=100, create=False)
    report = {item["channel"]: item for item in result["channels"]}
    assert set(report) == {"Шумный", "Чистый"}  # выключенный канал не читается и в отчёт не попадает
    assert (report["Шумный"]["seen"], report["Шумный"]["filtered"], report["Шумный"]["filtered_share"]) == (3, 2, 0.67)
    assert (report["Чистый"]["kept"], report["Чистый"]["filtered_share"]) == (1, 0.0)
    assert [item["channel"] for item in result["channels"]] == ["Шумный", "Чистый"]
