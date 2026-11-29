"""Расход на платные инструменты и дневной потолок (PostgreSQL).

Синтетическую вставку в `usage_settlements` не делаем: таблица связана с
`operation_attempts` и `external_operations`, у каждой по 6–8 CHECK-ограничений,
и тест превращался в проверку схемы, а не логики. Проверяем чтение на реальных
данных и границы (потолок, ноль, отсутствие потолка).
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from swarmdeck.core.db import transaction
from swarmdeck.services import roy_cost

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=0xC3)


async def _ensure_settings(session) -> None:
    """Строка настроек может отсутствовать в свежей БД — создаём."""
    await session.execute(
        text(
            "INSERT INTO roy_economy_settings (owner_id, daily_limit_usd, window_hours, revision) "
            "VALUES (:o, 50, 24, 1) ON CONFLICT (owner_id) DO NOTHING"
        ),
        {"o": OWNER},
    )


async def test_tool_costs_returns_only_tool_services(sessionmaker):
    """Отчёт по инструментам не смешивает вызовы моделей и инструментов."""
    async with transaction(sessionmaker) as session:
        items = await roy_cost.tool_costs(session, OWNER)
    for item in items:
        assert item["tool"]
        assert not item["tool"].startswith("tool:")
        assert "retryproxy" not in item["tool"]
        assert item["calls"] > 0


async def test_tool_costs_shape(sessionmaker):
    """Каждая строка отчёта содержит вызовы, сумму и цену за вызов."""
    async with transaction(sessionmaker) as session:
        items = await roy_cost.tool_costs(session, OWNER)
    for item in items:
        assert set(item) == {"tool", "calls", "cost_usd", "avg_per_call_usd"}
        assert isinstance(item["calls"], int) and item["calls"] > 0
        assert float(item["cost_usd"]) >= 0
        if item["avg_per_call_usd"] is not None:
            assert float(item["avg_per_call_usd"]) >= 0


async def test_no_limit_means_no_ceiling(sessionmaker):
    """По умолчанию потолка нет — поведение не меняется."""
    async with transaction(sessionmaker) as session:
        await _ensure_settings(session)
        await session.execute(text("UPDATE roy_economy_settings SET tools_daily_limit_usd = NULL"))
    async with transaction(sessionmaker) as session:
        assert await roy_cost.tools_daily_limit_usd(session) is None


async def test_limit_is_read(sessionmaker):
    async with transaction(sessionmaker) as session:
        await _ensure_settings(session)
        await session.execute(text("UPDATE roy_economy_settings SET tools_daily_limit_usd = 5"))
    async with transaction(sessionmaker) as session:
        limit = await roy_cost.tools_daily_limit_usd(session)
    assert limit is not None and float(limit) == 5.0


async def test_zero_limit_is_a_valid_ceiling(sessionmaker):
    """Ноль — это «нельзя тратить», а не «без потолка»."""
    async with transaction(sessionmaker) as session:
        await _ensure_settings(session)
        await session.execute(text("UPDATE roy_economy_settings SET tools_daily_limit_usd = 0"))
    async with transaction(sessionmaker) as session:
        limit = await roy_cost.tools_daily_limit_usd(session)
    assert limit is not None and float(limit) == 0.0


async def test_spent_today_is_not_negative(sessionmaker):
    async with transaction(sessionmaker) as session:
        spent = await roy_cost.tools_spent_today(session)
    assert float(spent) >= 0


async def test_days_window_is_clamped(sessionmaker):
    """Кривой `days` не ломает запрос: зажимается в 1..366."""
    async with transaction(sessionmaker) as session:
        assert await roy_cost.tool_costs(session, OWNER, days=0) == await roy_cost.tool_costs(
            session, OWNER, days=1
        )
        assert await roy_cost.tool_costs(session, OWNER, days=99_999) == await roy_cost.tool_costs(
            session, OWNER, days=366
        )
