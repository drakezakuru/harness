"""Cursor limits fail explicitly; session identity never collapses into seq."""

import json
import uuid

import pytest

from swarmdeck.services import task_stream
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import encode_cursor


def test_cursor_roundtrip_and_determinism():
    task = uuid.uuid4()
    a, b = uuid.uuid4(), uuid.uuid4()
    positions = {a: 1, b: 1}
    cursor = task_stream._encode(task, positions)
    assert task_stream._decode(cursor, task) == positions
    assert cursor == task_stream._encode(task, {b: 1, a: 1})
    assert task_stream._decode(None, task) == {}


@pytest.mark.parametrize("value", [None, {}, [], [1], [1, None, {}], [2, None, {}], [1, "bad", {}]])
def test_invalid_cursor_shape(value):
    with pytest.raises(SwarmError) as exc:
        task_stream._decode(encode_cursor(json.dumps(value).encode()), uuid.uuid4())
    assert exc.value.code == ErrorCode.validation_error


def test_history_bound_is_explicit_not_silent_truncation():
    with pytest.raises(SwarmError) as exc:
        task_stream._encode(uuid.uuid4(), {uuid.uuid4(): 1 for _ in range(100)})
    assert exc.value.code == ErrorCode.cursor_expired
    with pytest.raises(SwarmError) as exc:
        task_stream._decode("a" * 2049, uuid.uuid4())
    assert exc.value.code == ErrorCode.validation_error
