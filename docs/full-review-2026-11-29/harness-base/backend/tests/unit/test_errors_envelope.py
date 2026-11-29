import json

import pytest
from pydantic import ValidationError

from dontdo.guards.base import GuardViolation
from swarmdeck.wire.enums import CommandStatus
from swarmdeck.wire.envelope import (
    CommandResult,
    ErrorBody,
    parse_command_envelope,
)
from swarmdeck.wire.errors import (
    HTTP_STATUS,
    ErrorCode,
    ErrorDTO,
    SwarmError,
    error_from_guard,
)
from swarmdeck.wire.types import new_id

CMD = {
    "schema_version": "0.2",
    "command_id": "123e4567-e89b-42d3-a456-426614174000",
    "expected_revision": "7",
    "payload": {"hold_id": "0b9d2f1e-77aa-4c3b-8f10-5a6d7e8f9a0b"},
}


def test_every_error_code_has_http_status_and_russian_message():
    assert set(HTTP_STATUS) == set(ErrorCode)
    for code in ErrorCode:
        err = SwarmError(code)
        assert err.message and err.http_status == HTTP_STATUS[code]


def test_error_dto_carries_all_required_fields():
    err = SwarmError(ErrorCode.stale_revision, current_revision="9")
    dto = err.to_dto(new_id())
    assert dto.model_dump(mode="json").keys() == {
        "code", "message", "retryable", "correlation_id", "current_revision",
        "retry_after_ms", "operation_id", "field_errors",
    }
    assert dto.current_revision == "9" and dto.retryable is False
    assert SwarmError(ErrorCode.rate_limited, retry_after_ms=1500).retryable is True
    with pytest.raises(ValidationError):
        ErrorDTO.model_validate({**dto.model_dump(mode="json"), "extra": 1})


def test_guard_violation_maps_to_wire_code_and_unknown_code_is_forbidden():
    mapped = error_from_guard(GuardViolation("B32", "нет цены", code="budget_unknown"))
    assert mapped.code is ErrorCode.budget_unknown
    assert error_from_guard(GuardViolation("B99", "x", code="made_up")).code is ErrorCode.forbidden


def test_validation_error_does_not_echo_input():
    marker = "ZQ" * 12
    with pytest.raises(SwarmError) as caught:
        parse_command_envelope({**CMD, "command_id": marker})
    err = caught.value
    assert err.code is ErrorCode.validation_error
    assert marker not in json.dumps(err.to_dto(new_id()).model_dump(mode="json"))
    assert err.field_errors and err.field_errors[0].field == "command_id"


def test_parse_command_accepts_valid_and_rejects_bad_shapes():
    env = parse_command_envelope(json.dumps(CMD))
    assert env.command_id == CMD["command_id"] and env.expected_revision == "7"
    create = parse_command_envelope({**CMD, "expected_revision": None})
    assert create.expected_revision is None

    for bad in [
        {**CMD, "unknown": 1},
        {k: v for k, v in CMD.items() if k != "expected_revision"},
        {**CMD, "expected_revision": 7},
        {**CMD, "payload": []},
    ]:
        with pytest.raises(SwarmError) as caught:
            parse_command_envelope(bad)
        assert caught.value.code is ErrorCode.validation_error


def test_unsupported_schema_wins_before_other_validation():
    with pytest.raises(SwarmError) as caught:
        parse_command_envelope({"schema_version": "0.1", "garbage": True})
    assert caught.value.code is ErrorCode.unsupported_schema


def test_duplicate_keys_and_nan_are_validation_errors():
    for raw in ['{"schema_version":"0.2","schema_version":"0.2"}', '{"payload":{"a":NaN}}']:
        with pytest.raises(SwarmError) as caught:
            parse_command_envelope(raw)
        assert caught.value.code is ErrorCode.validation_error


def test_command_result_error_iff_rejected():
    cid = new_id()
    dto = SwarmError(ErrorCode.forbidden).to_dto(new_id())
    ok = CommandResult(command_id=cid, status=CommandStatus.completed)
    assert ok.replayed is False and ok.error is None
    rejected = CommandResult(command_id=cid, status=CommandStatus.rejected, error=dto)
    assert rejected.error.code is ErrorCode.forbidden
    with pytest.raises(ValidationError):
        CommandResult(command_id=cid, status=CommandStatus.rejected)
    with pytest.raises(ValidationError):
        CommandResult(command_id=cid, status=CommandStatus.accepted, error=dto)


def test_error_body_envelope():
    body = ErrorBody(error=SwarmError(ErrorCode.not_found).to_dto(new_id()))
    assert body.model_dump(mode="json")["schema_version"] == "0.2"
