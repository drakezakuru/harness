"""channel_analyst (pg): чтение постов канала из telegram_messages, ведомость «что заходит» для contenter'а.

Новых таблиц сервису не нужно: работает на общих `telegram_registry`/`telegram_messages` из миграций.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from swarmdeck.core.db import transaction
from swarmdeck.core.models.telegram import TelegramMessage, TelegramRegistry
from swarmdeck.services import channel_analyst
from swarmdeck.wire.errors import SwarmError

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=75)
NOW = datetime.now(UTC).replace(microsecond=0)


async def _seed_channel(session, *, label="@antivibedrake", kind="source", owner=OWNER):
    source = TelegramRegistry(id=uuid.uuid4(), owner_id=owner, kind=kind, label=label, enabled=True)
    session.add(source)
    await session.flush()
    return source


async def _add_post(session, source, rid, *, views, reactions, media="text", body="x", days_ago=1, hour=12):
    session.add(
        TelegramMessage(
            id=uuid.uuid4(),
            source_id=source.id,
            remote_id=str(rid),
            content_hash=f"h{rid}",
            body=body,
            metrics={"views": views, "forwards": 0, "replies": 0, "reactions": reactions, "media": media},
            published_at=NOW - timedelta(days=days_ago, hours=hour - 12),
        )
    )


async def test_load_posts_and_report(sessionmaker):
    async with transaction(sessionmaker) as session:
        source = await _seed_channel(session)
        for i in range(6):  # ровная текстовая масса: вовлечение 5 %
            await _add_post(session, source, f"t{i}", views=100, reactions=5)
        for i in range(3):  # фото заходят в 8 раз выше медианы
            await _add_post(session, source, f"p{i}", views=100, reactions=40, media="photo")
        report = await channel_analyst.build_report(session, OWNER, handle="antivibedrake")  # без «@» тоже находит
    assert report["channel"] == "@antivibedrake"
    assert report["summary"].posts_total == 9 and report["summary"].median_views == 100
    assert any("фото" in r and "заходят" in r for r in report["recommendations"])
    assert "Аналитика канала @antivibedrake · 30 дн." in report["text"]
    assert "Рекомендации contenter'у:" in report["text"]


async def test_load_posts_respects_period_and_limit(sessionmaker):
    async with transaction(sessionmaker) as session:
        source = await _seed_channel(session)
        await _add_post(session, source, "fresh", views=10, reactions=1, days_ago=2)
        await _add_post(session, source, "stale", views=10, reactions=1, days_ago=40)
        posts = await channel_analyst.load_posts(session, OWNER, source_id=source.id, days=30)
        posts_week = await channel_analyst.load_posts(session, OWNER, source_id=source.id, days=1)
    assert [p.remote_id for p in posts] == ["fresh"]
    assert posts_week == []


async def test_unknown_channel_and_bad_input(sessionmaker):
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError):
            await channel_analyst.load_posts(session, OWNER, handle="no_such_channel")
        with pytest.raises(SwarmError):
            await channel_analyst.load_posts(session, OWNER)  # ни handle, ни source_id
        with pytest.raises(SwarmError):
            await channel_analyst.load_posts(session, OWNER, handle="@")  # пустой handle
        bot = await _seed_channel(session, label="bot1", kind="bot")  # канал — только kind=source
        with pytest.raises(SwarmError):
            await channel_analyst.load_posts(session, OWNER, source_id=bot.id)


async def test_empty_channel_report_is_honest(sessionmaker):
    async with transaction(sessionmaker) as session:
        await _seed_channel(session)
        report = await channel_analyst.build_report(session, OWNER, handle="@antivibedrake")
    assert report["summary"].posts_total == 0
    assert "постов не найдено" in report["recommendations"][0]
    assert "постов 0" in report["text"]


async def test_foreign_owner_is_not_visible(sessionmaker):
    other = uuid.UUID(int=76)
    async with transaction(sessionmaker) as session:
        source = await _seed_channel(session)
        await _add_post(session, source, "t1", views=10, reactions=1)
        with pytest.raises(SwarmError):  # чужой канал по handle не резолвится
            await channel_analyst.build_report(session, other, handle="@antivibedrake")
        with pytest.raises(SwarmError):  # и по id тоже (B33 по духу: чужое не читаем)
            await channel_analyst.load_posts(session, other, source_id=source.id)
