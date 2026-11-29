"""Настоящий `events.emit` (без подмены) на PostgreSQL: события доменов попадают в реестр C08 и в feed, а не в dead_letter.

До этого сервисы эмитили внутренние имена вне реестра: outbox получал `dead_letter/unsupported_schema`, feed — ничего,
а тесты не замечали, потому что подменяют `emit` (`recorded_events`).
"""

import uuid

import pytest
from sqlalchemy import text

from swarmdeck.core.db import transaction
from swarmdeck.services import operations, stop, tasks
from swarmdeck.testing.factories import digest
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.c08_outbox import EventType
from swarmdeck.wire.enums import OperationKind, OperationSafety

pytestmark = pytest.mark.pg

REGISTERED = {event_type.value for event_type in EventType}


async def outbox(owner_sessionmaker):
    async with transaction(owner_sessionmaker) as session:
        return (
            await session.execute(
                text(
                    "SELECT e.type, e.entity_type, d.consumer, d.state, d.last_error_code "
                    "FROM outbox_events e JOIN outbox_deliveries d USING (event_id) ORDER BY e.occurred_at, d.consumer"
                )
            )
        ).all()


async def feed(owner_sessionmaker):
    async with transaction(owner_sessionmaker) as session:
        return (
            await session.execute(text("SELECT event_type, entity_type, payload, task_id FROM feed_events ORDER BY seq"))
        ).all()


async def test_task_events_are_registered_pending_and_visible_in_the_feed(sessionmaker, owner_sessionmaker):
    async with transaction(sessionmaker) as session:
        created = await tasks.create_task(session, goal="Синтетическая задача", created_by=uuid.uuid4())
        await tasks.pause_task(session, created.task_id, expected_revision=created.revision, reason="пауза")

    rows = await outbox(owner_sessionmaker)
    assert rows and {row.type for row in rows} == {"task.changed"} and {row.entity_type for row in rows} == {"task"}
    assert {row.state for row in rows} == {"pending"} and {row.last_error_code for row in rows} == {None}
    assert {row.consumer for row in rows} == {"telegram", "jsonl"}

    items = await feed(owner_sessionmaker)
    assert len(items) == 2 and {item.event_type for item in items} == {"task.changed"}
    assert all(item.payload == {"invalidate": True, "reason": "changed"} for item in items)
    assert {str(item.task_id) for item in items} == {created.task_id}


async def test_a_started_run_and_an_operation_are_registered_too(sessionmaker, owner_sessionmaker):
    run = await start_run(sessionmaker)
    async with transaction(sessionmaker) as session:
        op = await operations.prepare(
            session, kind=OperationKind.fetch, safety=OperationSafety.read_only, logical_action_key="fetch:registry",
            arguments_hash=digest("registry"), task_id=uuid.UUID(run.task_id),
        )
        await operations.dispatch(session, op.attempt.attempt_id, expected_revision=op.operation.revision)

    rows = await outbox(owner_sessionmaker)
    assert {row.type for row in rows} <= REGISTERED and {row.state for row in rows} == {"pending"}
    assert {"task.changed", "operation.changed"} <= {row.type for row in rows}
    kinds = {item.event_type for item in await feed(owner_sessionmaker)}
    assert {"task.changed", "operation.changed"} <= kinds <= REGISTERED  # system.changed — от подготовки хоста


async def test_the_stop_barrier_is_announced_as_a_system_change(sessionmaker, owner_sessionmaker):
    async with transaction(sessionmaker) as session:
        await stop.request_stop(session)

    rows = await outbox(owner_sessionmaker)
    assert rows and {row.type for row in rows} == {"system.changed"} and {row.entity_type for row in rows} == {"system"}
    assert {row.state for row in rows} == {"pending"}
    assert {item.entity_type for item in await feed(owner_sessionmaker)} == {"system"}


async def test_a_domain_without_an_exact_registry_place_still_dead_letters_visibly(sessionmaker, owner_sessionmaker):
    from swarmdeck.services import (
        budget,  # noqa: F401  (домен budget эмитит budget.* — пока вне реестра)
    )
    from swarmdeck.services.events import DomainEvent, emit

    async with transaction(sessionmaker) as session:
        await emit(
            session,
            DomainEvent(
                event_type="vendor.thing", entity_type="vendor_thing", entity_id=uuid.uuid4(),
                entity_revision=1, correlation_id=uuid.uuid4(),
            ),
        )
    rows = await outbox(owner_sessionmaker)
    assert {row.state for row in rows} == {"dead_letter"} and {row.last_error_code for row in rows} == {"unsupported_schema"}
    assert await feed(owner_sessionmaker) == []


async def test_budget_journal_and_rollback_events_reach_the_feed_with_registry_entities(sessionmaker, owner_sessionmaker):
    from swarmdeck.services.events import DomainEvent, emit

    attempt, session_id, point = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with transaction(sessionmaker) as session:
        for event_type, entity_type, payload in (
            ("budget.reserved", "budget_reservation", {"attempt_id": str(attempt)}),
            ("journal.entry_appended", "journal_entry", {"session_id": str(session_id)}),
            ("rollback.reverted", "revert_receipt", {"point_id": str(point)}),
        ):
            await emit(session, DomainEvent(
                event_type=event_type, entity_type=entity_type, entity_id=uuid.uuid4(), entity_revision=1,
                correlation_id=uuid.uuid4(), payload=payload,
            ))
    rows = await outbox(owner_sessionmaker)
    assert {row.state for row in rows} == {"pending"} and {row.last_error_code for row in rows} == {None}
    assert {(row.type, row.entity_type) for row in rows} == {
        ("usage.changed", "attempt"), ("session.changed", "session_run"), ("rollback.changed", "rollback_point"),
    }
    async with transaction(owner_sessionmaker) as session:
        ids = {
            (row.event_type, str(row.entity_id))
            for row in (await session.execute(text("SELECT event_type, entity_id FROM feed_events"))).all()
        }
    assert ids == {("usage.changed", str(attempt)), ("session.changed", str(session_id)), ("rollback.changed", str(point))}
