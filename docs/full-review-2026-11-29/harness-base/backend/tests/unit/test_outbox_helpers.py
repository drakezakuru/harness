"""services.outbox: проверки входа и классификация событий для dead-letter — без БД."""

from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from swarmdeck.services import outbox
from swarmdeck.wire.c08_outbox import SCHEMA_VERSION, Consumer
from swarmdeck.wire.errors import ErrorCode, SwarmError

IN_TX = SimpleNamespace(in_transaction=lambda: True)
OUT_OF_TX = SimpleNamespace(in_transaction=lambda: False)


def code_of(call, *args, **kwargs):
    with pytest.raises(SwarmError) as info:
        call(*args, **kwargs)
    return info.value.code


async def acode_of(call, *args, **kwargs):
    with pytest.raises(SwarmError) as info:
        await call(*args, **kwargs)
    return info.value.code


def test_every_operation_needs_an_open_transaction():
    assert code_of(outbox._require_transaction, OUT_OF_TX) == ErrorCode.state_conflict
    outbox._require_transaction(IN_TX)


def test_timestamps_must_be_timezone_aware():
    outbox._validate_at(None)
    outbox._validate_at(datetime.now(UTC))
    outbox._validate_at(datetime.now(timezone(timedelta(hours=3))))
    assert code_of(outbox._validate_at, datetime(2026, 10, 12)) == ErrorCode.validation_error


def test_consumer_accepts_enum_and_value_only():
    assert outbox._consumer(Consumer.telegram) is Consumer.telegram
    assert outbox._consumer("telegram") is Consumer.telegram
    for bad in ("sms", None, 5, ""):
        assert code_of(outbox._consumer, bad) == ErrorCode.validation_error


def test_dead_letter_code_is_none_for_a_supported_event():
    assert outbox._dead_letter_code("task.changed", SCHEMA_VERSION, "task") is None


def test_dead_letter_code_for_unknown_schema_event_type_or_entity():
    assert outbox._dead_letter_code("task.changed", "9.9", "task") == ErrorCode.unsupported_schema.value
    assert outbox._dead_letter_code("alien.changed", SCHEMA_VERSION, "task") == ErrorCode.unsupported_schema.value
    assert outbox._dead_letter_code("task.changed", SCHEMA_VERSION, "alien") == ErrorCode.unsupported_schema.value


def test_dead_letter_code_for_an_entity_that_does_not_belong_to_the_event_type():
    assert outbox._dead_letter_code("task.changed", SCHEMA_VERSION, "system") == ErrorCode.validation_error.value


@pytest.mark.parametrize("limit", [0, -1, outbox.MAX_CLAIM + 1, True, "10", None, 1.5])
async def test_claim_refuses_bad_limits_before_touching_the_database(limit):
    assert await acode_of(outbox.claim, IN_TX, Consumer.telegram, limit=limit) == ErrorCode.validation_error


async def test_claim_validates_transaction_consumer_and_time_in_that_order():
    assert await acode_of(outbox.claim, OUT_OF_TX, "sms") == ErrorCode.state_conflict
    assert await acode_of(outbox.claim, IN_TX, "sms") == ErrorCode.validation_error
    assert await acode_of(outbox.claim, IN_TX, Consumer.telegram, at=datetime(2026, 10, 12)) == ErrorCode.validation_error


def test_backoff_table_never_decreases_and_is_capped_at_one_minute():
    assert list(outbox._BACKOFF) == sorted(outbox._BACKOFF) and max(outbox._BACKOFF) == 60
