"""services.events._validate_common: форма доменного события проверяется до записи в БД."""

import uuid
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from swarmdeck.services import events
from swarmdeck.wire.errors import ErrorCode, SwarmError

ID = uuid.UUID(int=1)


def event(**over):
    base = dict(event_type="task.changed", entity_type="task", entity_id=ID, entity_revision=1, correlation_id=ID)
    return events.DomainEvent(**{**base, **over})


def test_a_minimal_event_passes_with_default_consumers():
    consumers, occurred_at = events._validate_common(event())
    assert [c.value for c in consumers] == ["telegram", "jsonl"] and occurred_at is None


def test_an_aware_timestamp_and_ids_are_accepted():
    moment = datetime(2026, 10, 13, tzinfo=UTC)
    _, occurred_at = events._validate_common(event(task_id=ID, run_id=ID, artifact_ids=(ID, uuid.UUID(int=2)), occurred_at=moment))
    assert occurred_at == moment


@pytest.mark.parametrize(
    "bad",
    [
        {"event_type": ""}, {"event_type": 5}, {"event_type": "я" * 65},
        {"entity_type": ""}, {"entity_type": "я" * 33},
        {"entity_id": str(ID)}, {"correlation_id": None}, {"artifact_ids": (str(ID),)},
        {"task_id": "t"}, {"run_id": 1},
        {"entity_revision": True}, {"entity_revision": "1"}, {"entity_revision": 0}, {"entity_revision": events.INT64_MAX + 1},
        {"payload": []},
        {"consumers": ()}, {"consumers": ["telegram"]}, {"consumers": ("nobody",)}, {"consumers": ("jsonl", "jsonl")},
        {"artifact_ids": (ID, ID)},
        {"occurred_at": datetime(2026, 10, 13)},
    ],
)
def test_malformed_events_are_refused_with_validation_error(bad):
    with pytest.raises(SwarmError) as caught:
        events._validate_common(replace(event(), **bad))
    assert caught.value.code is ErrorCode.validation_error


def test_the_upper_revision_bound_is_inclusive():
    events._validate_common(event(entity_revision=events.INT64_MAX))
