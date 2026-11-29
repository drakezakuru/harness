"""services.feed: чистые помощники — фильтры, ключ подписи, транзакция, преобразование строки outbox в событие ленты."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from dontdo.guards.base import GuardViolation
from swarmdeck.services import feed
from swarmdeck.wire.c09_feed import FeedFilter
from swarmdeck.wire.errors import ErrorCode, SwarmError

TASK, RUN = uuid.UUID(int=1), uuid.UUID(int=2)
SECRET = "sk-" + "a" * 40


def code_of(call, *args, **kwargs):
    with pytest.raises(SwarmError) as info:
        call(*args, **kwargs)
    return info.value


def row(**over):
    base = {
        "event_id": uuid.UUID(int=10), "event_type": "task.changed", "entity_type": "task", "entity_id": TASK, "entity_revision": 3,
        "occurred_at": datetime(2026, 10, 12, 12, 0, tzinfo=UTC), "task_id": TASK, "run_id": None, "correlation_id": uuid.UUID(int=11),
        "payload": {"invalidate": True, "reason": "changed"},
    }
    return {**base, **over}


def test_require_transaction_refuses_a_session_outside_a_transaction():
    assert code_of(feed._require_transaction, SimpleNamespace(in_transaction=lambda: False)).code == ErrorCode.state_conflict
    feed._require_transaction(SimpleNamespace(in_transaction=lambda: True))


@pytest.mark.parametrize("key", [b"x" * 31, "x" * 40, None, bytearray(b"x" * 40)])
def test_signing_key_must_be_32_plus_bytes(key):
    assert code_of(feed._validate_key, key).code == ErrorCode.validation_error


def test_signing_key_accepts_32_bytes():
    feed._validate_key(b"k" * 32)


def test_principal_must_be_a_valid_id():
    assert feed._validate_principal(str(uuid.uuid4()))
    with pytest.raises(SwarmError):
        feed._validate_principal("не id")


def test_filters_accept_instances_mappings_and_none_and_refuse_garbage():
    ready = FeedFilter()
    assert feed._filters(ready) is ready
    assert feed._filters(None) == FeedFilter() and feed._filters({}) == FeedFilter()
    assert feed._filters({"task_id": str(TASK)}).task_id == str(TASK)
    with pytest.raises(SwarmError):
        feed._filters({"event_types": ["нет-такого"]})


def test_matches_checks_event_entity_task_and_run_filters_together():
    event = row(run_id=RUN)
    assert feed._matches(event, FeedFilter())
    assert feed._matches(event, FeedFilter.model_validate({"event_types": ["task.changed"], "entity_types": ["task"], "task_id": str(TASK), "run_id": str(RUN)}))
    for bad in ({"event_types": ["system.changed"]}, {"entity_types": ["system"]}, {"task_id": str(uuid.uuid4())}, {"run_id": str(uuid.uuid4())}):
        assert not feed._matches(event, FeedFilter.model_validate(bad))
    assert not feed._matches(row(run_id=None), FeedFilter.model_validate({"run_id": str(RUN)}))


def test_expired_error_carries_the_watermark_revision():
    error = feed._expired_error(GuardViolation("B1", "курсор устарел"), 12)
    assert error.watermark == error.current_revision and error.watermark


def test_feed_event_builds_a_typed_event_from_an_outbox_row():
    event = feed._feed_event(row(run_id=RUN), cursor="abc_DEF-123")
    assert event.cursor == "abc_DEF-123" and event.event_type.value == "task.changed"
    assert event.task_id == str(TASK) and event.run_id == str(RUN) and event.entity_ref.id == str(TASK)
    assert feed._feed_event(row(task_id=None), cursor="abcdef").task_id is None


def test_log_events_carry_a_log_payload_and_other_events_an_invalidation():
    log = feed._feed_event(row(event_type="log.appended", payload={"level": "info", "message": "готово", "service": "worker"}), cursor="abcdef")
    assert log.payload.message == "готово" and log.payload.level.value == "info"
    with pytest.raises(SwarmError):  # лог без полей лога — не инвалидация
        feed._feed_event(row(event_type="log.appended", payload={"invalidate": True, "reason": "changed"}), cursor="abcdef")


def test_feed_event_refuses_secrets_unknown_types_and_bad_payloads():
    clean = {"level": "info", "message": "ключ скрыт", "service": "w"}  # то же событие без секрета проходит, значит отказ — от защиты
    assert feed._feed_event(row(event_type="log.appended", payload=clean), cursor="abcdef")
    with pytest.raises(SwarmError):
        feed._feed_event(row(event_type="log.appended", payload={"level": "info", "message": f"ключ {SECRET}", "service": "w"}), cursor="abcdef")
    assert code_of(feed._feed_event, row(event_type="alien.changed"), cursor="abcdef").code == ErrorCode.unsupported_schema
    with pytest.raises(SwarmError):
        feed._feed_event(row(payload={"unexpected": 1}), cursor="abcdef")
