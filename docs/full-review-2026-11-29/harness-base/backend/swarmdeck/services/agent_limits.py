"""Лимиты агента (шаги цикла и предел ответа модели): значение владельца из БД поверх env, короткий кэш."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.roy_control import audit as roy_audit
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time, int_to_rev

STEPS_RANGE = (10, 5000)
TOKENS_RANGE = (256, 32768)
ENTITY_ID = uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/agent-limit-settings")
_CACHE_SECONDS = 30.0


@dataclass(frozen=True)
class AgentLimits:
    max_steps: int | None
    max_tokens: int | None
    revision: int
    updated_at: str


def as_dict(limits: AgentLimits, *, env_steps: int, env_tokens: int) -> dict:
    return {
        "schema_version": "0.2",
        "revision": int_to_rev(limits.revision),
        "updated_at": limits.updated_at,
        "max_steps": limits.max_steps,
        "max_tokens": limits.max_tokens,
        "effective_max_steps": limits.max_steps if limits.max_steps is not None else env_steps,
        "effective_max_tokens": limits.max_tokens if limits.max_tokens is not None else env_tokens,
        "env_max_steps": env_steps,
        "env_max_tokens": env_tokens,
        "steps_range": list(STEPS_RANGE),
        "tokens_range": list(TOKENS_RANGE),
    }


def _check(value: object, bounds: tuple[int, int]) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not bounds[0] <= value <= bounds[1]:
        raise SwarmError(ErrorCode.validation_error)
    return value


async def get_limits(session: AsyncSession) -> AgentLimits:
    row = (await session.execute(text(
        "SELECT max_steps, max_tokens, revision, updated_at FROM agent_limit_settings WHERE singleton_id = 1"
    ))).one_or_none()
    if row is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    return AgentLimits(row.max_steps, row.max_tokens, row.revision, format_time(row.updated_at))


async def set_limits(
    session: AsyncSession, *, max_steps: object, max_tokens: object, expected_revision: int,
    actor_id: uuid.UUID, correlation_id: uuid.UUID,
) -> AgentLimits:
    steps, tokens = _check(max_steps, STEPS_RANGE), _check(max_tokens, TOKENS_RANGE)
    current = (await session.execute(text(
        "SELECT max_steps, max_tokens, revision FROM agent_limit_settings WHERE singleton_id = 1 FOR UPDATE"
    ))).one_or_none()
    if current is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    if current.revision != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(current.revision))
    if (current.max_steps, current.max_tokens) == (steps, tokens):
        return await get_limits(session)
    await session.execute(
        text("UPDATE agent_limit_settings SET max_steps = :s, max_tokens = :t, revision = revision + 1, "
             "updated_at = transaction_timestamp() WHERE singleton_id = 1"),
        {"s": steps, "t": tokens},
    )
    updated = await get_limits(session)
    await roy_audit.append_legacy(
        session,
        actor_id=actor_id,
        action="agent_limits.changed",
        entity_type="agent_limit_settings",
        entity_id=ENTITY_ID,
        before={"max_steps": current.max_steps, "max_tokens": current.max_tokens},
        after={"max_steps": steps, "max_tokens": tokens},
        revision=updated.revision,
    )
    return updated


class LimitsResolver:
    """Эффективные лимиты для запуска: БД (владелец) → env; кэш 30 с, при недоступной БД — значения env."""

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], *, env_steps: int, env_tokens: int, clock=time.monotonic) -> None:
        self._sm, self._env_steps, self._env_tokens, self._clock = sessionmaker, env_steps, env_tokens, clock
        self._cached: tuple[float, int, int] | None = None

    async def _load(self) -> tuple[int, int]:
        now = self._clock()
        if self._cached is not None and now - self._cached[0] < _CACHE_SECONDS:
            return self._cached[1], self._cached[2]
        try:
            async with transaction(self._sm) as session:
                limits = await get_limits(session)
            steps = limits.max_steps if limits.max_steps is not None else self._env_steps
            tokens = limits.max_tokens if limits.max_tokens is not None else self._env_tokens
        except Exception:  # noqa: BLE001 — настройка не должна ронять запуск
            steps, tokens = self._env_steps, self._env_tokens
        self._cached = (now, steps, tokens)
        return steps, tokens

    async def max_steps(self) -> int:
        return (await self._load())[0]

    async def max_tokens(self) -> int:
        return (await self._load())[1]
