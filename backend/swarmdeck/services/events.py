"""Публикация событий C08/C09 в транзакции бизнес-изменения."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import assert_no_secrets
from swarmdeck.core.models.feed import FeedEvent as FeedEventRow
from swarmdeck.core.models.outbox import OutboxDelivery
from swarmdeck.core.models.outbox import OutboxEvent as OutboxEventRow
from swarmdeck.wire.c08_outbox import (
    EVENT_ENTITY_TYPES,
    SCHEMA_VERSION,
    Consumer,
    EntityType,
    EventType,
)
from swarmdeck.wire.c09_feed import InvalidatePayload, InvalidationReason, LogPayload
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard, error_from_validation
from swarmdeck.wire.types import INT64_MAX


@dataclass(frozen=True)
class Registered:
    """Как внутреннее событие выглядит в закрытом реестре C08: тип, сущность и причина инвалидации."""

    event_type: EventType
    entity_type: EntityType
    reason: InvalidationReason
    entity_id: uuid.UUID | None = None  # если сущность реестра — не та, что у внутреннего события (id берётся из payload)


# Внутренние имена событий (`task.created`, `system.stop_ack`, …) описывают, что произошло, и нужны журналам и тестам.
# Наружу (outbox/feed) уходит только реестр C08: «сущность изменилась — перечитай». Маршрут: (домен, внутренняя сущность) →
# (тип события, сущность реестра, ключ payload с id сущности реестра, если он иной). Что вне таблицы, остаётся видимым dead_letter.
_ROUTES: dict[tuple[str, str], tuple[EventType, EntityType, str | None]] = {
    ("task", "task"): (EventType.task_changed, EntityType.task, None),
    ("approval", "approval"): (EventType.approval_changed, EntityType.approval, None),
    ("operation", "operation"): (EventType.operation_changed, EntityType.operation, None),
    ("system", "system"): (EventType.system_changed, EntityType.system, None),
    ("system", "system_control"): (EventType.system_changed, EntityType.system, None),
    ("system", "stop_barrier"): (EventType.system_changed, EntityType.system, None),
    # бюджет: платная попытка — сущность `attempt` (id из payload), сверка границ — состояние системы
    ("budget", "budget_reservation"): (EventType.usage_changed, EntityType.attempt, "attempt_id"),
    ("budget", "budget_reconciliation"): (EventType.system_changed, EntityType.system, None),
    # журнал: и сессия, и запись журнала — изменение сессии (id сессии из payload)
    ("journal", "session_run"): (EventType.session_changed, EntityType.session_run, None),
    ("journal", "journal_entry"): (EventType.session_changed, EntityType.session_run, "session_id"),
    # откат: и точка, и квитанция отката — изменение точки (id точки из payload)
    # промпты: изменение указателя «текущая версия» — изменение сущности `prompt_bundle` (id указателя стабилен)
    ("prompt", "prompt_pointer"): (EventType.prompt_changed, EntityType.prompt_bundle, None),
    ("rollback", "rollback_point"): (EventType.rollback_changed, EntityType.rollback_point, None),
    ("rollback", "revert_receipt"): (EventType.rollback_changed, EntityType.rollback_point, "point_id"),
}
_SETTLED_SUFFIXES = frozenset({"succeeded", "failed", "finished", "settled", "consumed", "expired"})


def classify(event: DomainEvent) -> Registered | None:
    """Отображение внутреннего события в реестр C08; `None` — для имени или сущности без места в реестре."""
    prefix, _, suffix = event.event_type.partition(".")
    route = _ROUTES.get((prefix, event.entity_type))
    if route is None or not suffix:
        return None
    event_type, entity_type, id_key = route
    entity_id = None
    if id_key is not None:
        try:
            entity_id = uuid.UUID(str(event.payload[id_key]))
        except (KeyError, ValueError):
            return None  # id сущности реестра неизвестен — не выдумываем, событие остаётся видимым dead_letter
    if suffix == "reconciled":
        reason = InvalidationReason.reconciled
    elif suffix in _SETTLED_SUFFIXES:
        reason = InvalidationReason.settled
    else:
        reason = InvalidationReason.changed
    return Registered(event_type, entity_type, reason, entity_id)


@dataclass(frozen=True)
class DomainEvent:
    event_type: str
    entity_type: str
    entity_id: uuid.UUID
    entity_revision: int
    correlation_id: uuid.UUID
    payload: dict[str, Any] = field(default_factory=dict)
    task_id: uuid.UUID | None = None
    run_id: uuid.UUID | None = None
    artifact_ids: tuple[uuid.UUID, ...] = ()
    consumers: tuple[str, ...] = ("telegram", "jsonl")
    occurred_at: datetime | None = None


def _validate_common(event: DomainEvent) -> tuple[list[Consumer], datetime | None]:
    if not isinstance(event.event_type, str) or not event.event_type or len(event.event_type.encode()) > 128:
        raise SwarmError(ErrorCode.validation_error)
    if not isinstance(event.entity_type, str) or not event.entity_type or len(event.entity_type.encode()) > 64:
        raise SwarmError(ErrorCode.validation_error)
    for value in (event.entity_id, event.correlation_id, *event.artifact_ids):
        if not isinstance(value, uuid.UUID):
            raise SwarmError(ErrorCode.validation_error)
    for value in (event.task_id, event.run_id):
        if value is not None and not isinstance(value, uuid.UUID):
            raise SwarmError(ErrorCode.validation_error)
    if isinstance(event.entity_revision, bool) or not isinstance(event.entity_revision, int):
        raise SwarmError(ErrorCode.validation_error)
    if not 1 <= event.entity_revision <= INT64_MAX:
        raise SwarmError(ErrorCode.validation_error)
    if not isinstance(event.payload, dict):
        raise SwarmError(ErrorCode.validation_error)
    if not isinstance(event.consumers, tuple) or not event.consumers:
        raise SwarmError(ErrorCode.validation_error)
    try:
        consumers = [Consumer(value) for value in event.consumers]
    except (TypeError, ValueError) as exc:
        raise SwarmError(ErrorCode.validation_error) from exc
    if len(set(consumers)) != len(consumers) or len(set(event.artifact_ids)) != len(event.artifact_ids):
        raise SwarmError(ErrorCode.validation_error)
    if event.occurred_at is not None and (
        event.occurred_at.tzinfo is None or event.occurred_at.utcoffset() is None
    ):
        raise SwarmError(ErrorCode.validation_error)
    return consumers, event.occurred_at


def _typed_payload(event: DomainEvent, event_type: EventType) -> dict[str, Any]:
    try:
        if event_type is EventType.log_appended:
            payload = LogPayload.model_validate(event.payload)
        else:
            payload = InvalidatePayload.model_validate(event.payload)
        return payload.model_dump(mode="json")
    except ValidationError as exc:
        raise error_from_validation(exc) from exc


async def emit(session: AsyncSession, event: DomainEvent) -> uuid.UUID:
    """Добавляет outbox и feed в caller-owned transaction; commit и сеть остаются снаружи."""
    if not session.in_transaction():
        raise SwarmError(ErrorCode.state_conflict)

    try:
        assert_no_secrets(event.payload, rule="B7")
    except GuardViolation as violation:
        raise error_from_guard(violation) from None

    consumers, occurred_at = _validate_common(event)
    registered = None
    try:
        event_type = EventType(event.event_type)
    except ValueError:
        event_type = None
        registered = classify(event)
        if registered is not None:
            event_type = registered.event_type

    supported = event_type is not None
    feed_payload: dict[str, Any] | None = None
    stored_entity_type = event.entity_type
    stored_entity_id = event.entity_id
    if event_type is not None:
        if registered is not None:
            entity_type = registered.entity_type
            feed_payload = InvalidatePayload(invalidate=True, reason=registered.reason).model_dump(mode="json")
        else:
            try:
                entity_type = EntityType(event.entity_type)
            except ValueError as exc:
                raise SwarmError(ErrorCode.validation_error) from exc
            feed_payload = _typed_payload(event, event_type)
        if entity_type not in EVENT_ENTITY_TYPES[event_type]:
            raise SwarmError(ErrorCode.validation_error)
        stored_entity_type = entity_type.value
        if registered is not None and registered.entity_id is not None:
            stored_entity_id = registered.entity_id
    stored_event_type = event_type.value if event_type is not None else event.event_type

    event_id = uuid.uuid4()
    if occurred_at is None:
        occurred_at = await session.scalar(text("SELECT transaction_timestamp()"))
    initial_state = "pending" if supported else "dead_letter"
    initial_error = None if supported else ErrorCode.unsupported_schema.value

    outbox_row = OutboxEventRow(
            event_id=event_id,
            event_type=stored_event_type,
            schema_version=SCHEMA_VERSION,
            entity_type=stored_entity_type,
            entity_id=stored_entity_id,
            entity_revision=event.entity_revision,
            occurred_at=occurred_at,
            payload_ref=None,
            artifact_ids=list(event.artifact_ids),
            correlation_id=event.correlation_id,
        )
    session.add(outbox_row)
    await session.flush()
    for consumer in consumers:
        session.add(
            OutboxDelivery(
                event_id=event_id,
                consumer=consumer.value,
                state=initial_state,
                attempt_no=0,
                lease_epoch=0,
                last_error_code=initial_error,
            )
        )

    # Feed counter stays locked through caller commit and follows all earlier C0 locks.
    await session.flush()
    if feed_payload is not None:
        row = (
            await session.execute(
                text(
                    "UPDATE feed_counters SET last_seq = last_seq + 1 "
                    "WHERE feed_id = 'system' RETURNING generation, last_seq"
                )
            )
        ).one_or_none()
        if row is None:
            raise SwarmError(ErrorCode.dependency_unavailable)
        _, seq = row
        session.add(
            FeedEventRow(
                feed_id="system",
                seq=seq,
                event_id=event_id,
                event_type=stored_event_type,
                entity_type=stored_entity_type,
                entity_id=stored_entity_id,
                entity_revision=event.entity_revision,
                occurred_at=occurred_at,
                task_id=event.task_id,
                run_id=event.run_id,
                correlation_id=event.correlation_id,
                payload=feed_payload,
            )
        )
        await session.flush()
        await session.execute(text("SELECT pg_notify('swarmdeck_feed', 'system')"))
    await session.execute(
        text("SELECT pg_notify('swarmdeck_outbox', :event_id)"),
        {"event_id": str(event_id)},
    )
    return event_id
