"""Общий путь команды: правила ревизии, ответы на отказ/принято/выполнено, строгий разбор тела."""

import json
import uuid

import pytest

from swarmdeck.api.commanding import (
    MAX_BODY_BYTES,
    command_response,
    parse_payload,
    read_body,
    require_create,
    require_revision,
)
from swarmdeck.wire.enums import CommandStatus
from swarmdeck.wire.envelope import CommandEnvelope, CommandResult, parse_command_envelope
from swarmdeck.wire.errors import ErrorCode, ErrorDTO, FieldError, SwarmError


def envelope(revision=None, payload=None) -> CommandEnvelope:
    return parse_command_envelope({"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": revision, "payload": payload or {}})


def test_creating_requires_a_null_revision_and_changing_requires_one():
    require_create(envelope(None))
    with pytest.raises(SwarmError) as created_with_revision:
        require_create(envelope("3"))
    assert created_with_revision.value.code is ErrorCode.validation_error
    assert created_with_revision.value.field_errors == [FieldError(field="expected_revision", code="revision_rule")]
    assert require_revision(envelope("3")) == "3"
    with pytest.raises(SwarmError) as missing:
        require_revision(envelope(None))
    assert missing.value.code is ErrorCode.validation_error


@pytest.mark.parametrize(
    "raw",
    [b"[]", b"not json", b'{"schema_version":"0.2","schema_version":"0.2"}', b'{"schema_version":"0.2","command_id":NaN}'],
)
def test_a_malformed_or_ambiguous_body_is_a_validation_error(raw):
    with pytest.raises(SwarmError) as error:
        parse_command_envelope(raw)
    assert error.value.code is ErrorCode.validation_error


def test_another_schema_version_is_refused_with_its_own_code():
    with pytest.raises(SwarmError) as error:
        parse_command_envelope(json.dumps({"schema_version": "9.9", "command_id": str(uuid.uuid4()), "expected_revision": None, "payload": {}}))
    assert error.value.code is ErrorCode.unsupported_schema


def test_an_invalid_payload_names_the_field_and_hides_the_value():
    from pydantic import BaseModel, ConfigDict

    class Payload(BaseModel):
        model_config = ConfigDict(extra="forbid")
        count: int

    with pytest.raises(SwarmError) as error:
        parse_payload(Payload, envelope(payload={"count": "секрет-в-значении"}))
    assert error.value.code is ErrorCode.validation_error and "секрет-в-значении" not in repr(error.value.field_errors)


def result(status, **extra):
    return CommandResult(command_id=str(uuid.uuid4()), status=status, **extra)


def test_the_response_status_follows_the_command_status():
    assert command_response(result(CommandStatus.completed, result={"ok": True}), 201).status_code == 201
    assert command_response(result(CommandStatus.accepted), 201).status_code == 202
    rejected = result(CommandStatus.rejected, error=ErrorDTO(code=ErrorCode.stale_revision, message="x", retryable=False, correlation_id=str(uuid.uuid4())))
    response = command_response(rejected, 200)
    assert response.status_code == 409 and json.loads(response.body)["error"]["code"] == "stale_revision"


class FakeRequest:
    def __init__(self, chunks, declared=None):
        self.headers = {} if declared is None else {"content-length": str(declared)}
        self._chunks = chunks

    async def stream(self):
        for chunk in self._chunks:
            yield chunk


async def test_the_body_limit_applies_to_the_declared_and_the_actual_size():
    assert await read_body(FakeRequest([b"ab", b"cd"]), limit=10) == b"abcd"
    with pytest.raises(SwarmError) as declared:
        await read_body(FakeRequest([b"x"], declared=11), limit=10)
    assert declared.value.code is ErrorCode.payload_too_large
    with pytest.raises(SwarmError) as streamed:  # заголовок соврал или отсутствует
        await read_body(FakeRequest([b"x" * 6, b"x" * 6]), limit=10)
    assert streamed.value.code is ErrorCode.payload_too_large
    assert MAX_BODY_BYTES == 256 * 1024
