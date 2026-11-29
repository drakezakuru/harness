"""Переключатели возможностей: владелец может выключить поиск, браузер и песочницы; включить можно только то, что настроено в env.

Бот и панель не выключаются (решение владельца 2026-10-11). В БД хранится только список «выключено владельцем»;
действует при старте процесса, поэтому после смены нужен перезапуск (его запускает владелец отдельной командой)."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.roy_control import audit as roy_audit
from swarmdeck.services import events
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time, int_to_rev

FEATURES = ("search", "browser", "sandbox")
ENTITY_ID = uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/feature-switches")


@dataclass(frozen=True)
class FeatureSwitches:
    revision: int
    updated_at: str
    disabled: tuple[str, ...]

    def as_dict(self, *, configured: dict[str, bool], running: dict[str, bool]) -> dict[str, Any]:
        items = []
        for name in FEATURES:
            wanted = configured.get(name, False) and name not in self.disabled
            items.append({
                "feature": name, "configured": configured.get(name, False), "disabled_by_owner": name in self.disabled,
                "running": running.get(name, False), "restart_needed": wanted != running.get(name, False),
            })
        return {"schema_version": "0.2", "revision": int_to_rev(self.revision), "updated_at": self.updated_at, "features": items}


def validate_disabled(value: Any) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise SwarmError(ErrorCode.validation_error)
    if len(set(value)) != len(value) or any(item not in FEATURES for item in value):
        raise SwarmError(ErrorCode.validation_error)
    return [name for name in FEATURES if name in value]


async def get_feature_switches(session: AsyncSession) -> FeatureSwitches:
    row = (await session.execute(text("SELECT disabled, revision, updated_at FROM feature_switches WHERE singleton_id = 1"))).one_or_none()
    if row is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    return FeatureSwitches(row.revision, format_time(row.updated_at), tuple(validate_disabled(list(row.disabled or []))))


async def load_disabled(sessionmaker: async_sessionmaker[AsyncSession]) -> frozenset[str]:
    """Для старта процесса: при недоступной таблице возвращает пустое множество (env остаётся единственным источником)."""
    try:
        async with transaction(sessionmaker) as session:
            return frozenset((await get_feature_switches(session)).disabled)
    except Exception:  # noqa: BLE001 — запуск не должен падать из-за переключателей: действует env
        return frozenset()


async def set_feature_switches(
    session: AsyncSession, disabled: list[str], *, expected_revision: int, actor_id: uuid.UUID, correlation_id: uuid.UUID
) -> FeatureSwitches:
    wanted = validate_disabled(disabled)
    current = (await session.execute(text(
        "SELECT disabled, revision FROM feature_switches WHERE singleton_id = 1 FOR UPDATE"
    ))).one_or_none()
    if current is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    if current.revision != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(current.revision))
    if list(current.disabled or []) == wanted:
        return await get_feature_switches(session)
    updated = (await session.execute(text("""
UPDATE feature_switches SET disabled = CAST(:disabled AS jsonb), revision = revision + 1,
    updated_by = :actor_id, updated_at = transaction_timestamp()
WHERE singleton_id = 1 RETURNING revision
"""), {"disabled": json.dumps(wanted), "actor_id": actor_id})).one()
    await roy_audit.append_legacy(
        session,
        actor_id=actor_id,
        action="features.changed",
        entity_type="owner_settings",
        entity_id=ENTITY_ID,
        before={"disabled": list(current.disabled or [])},
        after={"disabled": wanted},
        revision=updated.revision,
    )
    await events.emit(session, events.DomainEvent(
        event_type="system.changed", entity_type="system", entity_id=ENTITY_ID, entity_revision=updated.revision,
        correlation_id=correlation_id, payload={"invalidate": True, "reason": "changed"},
    ))
    return await get_feature_switches(session)
