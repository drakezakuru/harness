"""Отображение внутренних событий в закрытый реестр C08 (без БД)."""

import uuid

import pytest

from swarmdeck.services.events import DomainEvent, classify
from swarmdeck.wire.c08_outbox import EntityType, EventType
from swarmdeck.wire.c09_feed import InvalidationReason


def event(event_type, entity_type):
    return DomainEvent(
        event_type=event_type, entity_type=entity_type, entity_id=uuid.uuid4(), entity_revision=1,
        correlation_id=uuid.uuid4(),
    )


@pytest.mark.parametrize(
    ("event_type", "entity_type", "expected_type", "expected_entity", "reason"),
    [
        ("task.created", "task", EventType.task_changed, EntityType.task, InvalidationReason.changed),
        ("task.state_changed", "task", EventType.task_changed, EntityType.task, InvalidationReason.changed),
        ("task.finished", "task", EventType.task_changed, EntityType.task, InvalidationReason.settled),
        ("approval.requested", "approval", EventType.approval_changed, EntityType.approval, InvalidationReason.changed),
        ("approval.consumed", "approval", EventType.approval_changed, EntityType.approval, InvalidationReason.settled),
        ("operation.dispatched", "operation", EventType.operation_changed, EntityType.operation, InvalidationReason.changed),
        ("operation.succeeded", "operation", EventType.operation_changed, EntityType.operation, InvalidationReason.settled),
        ("operation.reconciled", "operation", EventType.operation_changed, EntityType.operation, InvalidationReason.reconciled),
        ("prompt.published", "prompt_pointer", EventType.prompt_changed, EntityType.prompt_bundle, InvalidationReason.changed),
        ("system.paused", "system_control", EventType.system_changed, EntityType.system, InvalidationReason.changed),
        ("system.stop_ack", "stop_barrier", EventType.system_changed, EntityType.system, InvalidationReason.changed),
        ("system.stopped", "stop_barrier", EventType.system_changed, EntityType.system, InvalidationReason.changed),
    ],
)
def test_internal_events_map_to_the_registry(event_type, entity_type, expected_type, expected_entity, reason):
    registered = classify(event(event_type, entity_type))
    assert (registered.event_type, registered.entity_type, registered.reason) == (expected_type, expected_entity, reason)


ATTEMPT = str(uuid.UUID(int=0xA77))
SESSION = str(uuid.UUID(int=0x5E5))
POINT = str(uuid.UUID(int=0x901))


def with_payload(event_type, entity_type, **payload):
    return DomainEvent(
        event_type=event_type, entity_type=entity_type, entity_id=uuid.uuid4(), entity_revision=1,
        correlation_id=uuid.uuid4(), payload=payload,
    )


@pytest.mark.parametrize(
    ("event", "expected_type", "expected_entity", "expected_id"),
    [
        (with_payload("budget.reserved", "budget_reservation", attempt_id=ATTEMPT), EventType.usage_changed, EntityType.attempt, ATTEMPT),
        (with_payload("budget.settled", "budget_reservation", attempt_id=ATTEMPT), EventType.usage_changed, EntityType.attempt, ATTEMPT),
        (with_payload("budget.reconciled", "budget_reconciliation", scopes=["paid_global"]), EventType.system_changed, EntityType.system, None),
        (with_payload("journal.session_started", "session_run"), EventType.session_changed, EntityType.session_run, None),
        (with_payload("journal.entry_appended", "journal_entry", session_id=SESSION), EventType.session_changed, EntityType.session_run, SESSION),
        (with_payload("rollback.point_captured", "rollback_point"), EventType.rollback_changed, EntityType.rollback_point, None),
        (with_payload("rollback.reverted", "revert_receipt", point_id=POINT), EventType.rollback_changed, EntityType.rollback_point, POINT),
    ],
)
def test_budget_journal_and_rollback_events_map_to_exact_registry_entities(event, expected_type, expected_entity, expected_id):
    registered = classify(event)
    assert (registered.event_type, registered.entity_type) == (expected_type, expected_entity)
    assert (None if registered.entity_id is None else str(registered.entity_id)) == expected_id


@pytest.mark.parametrize(
    "event",
    [
        with_payload("budget.reserved", "budget_reservation"),  # id попытки неизвестен — не выдумываем
        with_payload("budget.reserved", "budget_reservation", attempt_id="not-a-uuid"),
        with_payload("journal.entry_appended", "journal_entry"),
        with_payload("rollback.reverted", "revert_receipt", point_id=7),
        with_payload("budget.reserved", "task", attempt_id=ATTEMPT),  # сущность не та, что у домена
        with_payload("vendor.thing", "task"),
        with_payload("task", "task"),  # без действия
        with_payload("", "task"),
        with_payload("task.created", "operation"),
        with_payload("system.paused", "task"),
    ],
)
def test_events_without_an_exact_registry_place_are_left_unmapped(event):
    assert classify(event) is None
