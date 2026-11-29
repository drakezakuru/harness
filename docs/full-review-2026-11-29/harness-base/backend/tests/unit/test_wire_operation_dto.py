import uuid

import pytest
from pydantic import ValidationError

from swarmdeck.wire.c04_operation import Attempt, ExternalOperation

_ID = str(uuid.uuid4())
_OTHER_ID = str(uuid.uuid4())
_TIME = "2026-10-08T12:00:00.000000Z"
_DIGEST = "sha256:" + "a" * 64

_ATTEMPT_NULLABLE = {
    "run_id",
    "outcome",
    "source_id",
    "source_revision",
    "price_revision",
    "reservation_id",
    "provider_request_ref",
    "finished_at",
}

_OPERATION_NULLABLE = {
    "task_id",
    "origin_run_id",
    "approval_id",
    "result_artifact_id",
    "source_revision",
    "outcome_evidence_id",
    "unknown_reason",
}


def _attempt(**overrides):
    data = {
        "attempt_id": _ID,
        "operation_id": _OTHER_ID,
        "attempt_no": 1,
        "run_id": None,
        "state": "dispatched",
        "outcome": None,
        "sent": "yes",
        "source_id": None,
        "source_revision": None,
        "price_revision": None,
        "reservation_id": None,
        "provider_request_ref": None,
        "started_at": _TIME,
        "finished_at": None,
        "accounting_revision": "1",
    }
    data.update(overrides)
    return data


def _operation(**overrides):
    data = {
        "operation_id": _ID,
        "revision": "1",
        "task_id": None,
        "origin_run_id": None,
        "approval_id": None,
        "result_artifact_id": None,
        "logical_action_key": "llm:complete",
        "kind": "llm",
        "safety": "nonrepeatable",
        "arguments_hash": _DIGEST,
        "source_revision": None,
        "state": "succeeded",
        "outcome_evidence_id": None,
        "unknown_reason": None,
        "attempt_ids": [_OTHER_ID],
    }
    data.update(overrides)
    return data


def test_attempt_and_operation_accept_wire_primitives() -> None:
    attempt = Attempt.model_validate(_attempt())
    operation = ExternalOperation.model_validate(_operation())
    assert attempt.attempt_no == 1
    assert attempt.state == "dispatched"
    assert attempt.sent == "yes"
    assert operation.revision == "1"
    assert operation.kind == "llm"
    assert operation.safety == "nonrepeatable"
    assert operation.arguments_hash == _DIGEST
    assert operation.attempt_ids == [_OTHER_ID]


def test_attempt_and_operation_are_frozen() -> None:
    attempt = Attempt.model_validate(_attempt())
    operation = ExternalOperation.model_validate(_operation())
    with pytest.raises(ValidationError):
        attempt.state = "final"
    with pytest.raises(ValidationError):
        operation.revision = "2"


def test_attempt_and_operation_forbid_extra_fields() -> None:
    with pytest.raises(ValidationError):
        Attempt.model_validate(_attempt(provider_api_key="secret"))
    with pytest.raises(ValidationError):
        ExternalOperation.model_validate(_operation(remote_url="https://internal.example"))


@pytest.mark.parametrize("field", sorted(Attempt.model_fields))
def test_attempt_has_no_defaults_and_requires_every_field(field: str) -> None:
    data = _attempt()
    data.pop(field)
    with pytest.raises(ValidationError):
        Attempt.model_validate(data)


@pytest.mark.parametrize("field", sorted(ExternalOperation.model_fields))
def test_external_operation_has_no_defaults_and_requires_every_field(field: str) -> None:
    data = _operation()
    data.pop(field)
    with pytest.raises(ValidationError):
        ExternalOperation.model_validate(data)


@pytest.mark.parametrize("field", sorted(Attempt.model_fields))
def test_attempt_accepts_none_only_where_the_type_allows_it(field: str) -> None:
    data = _attempt(**{field: None})
    if field in _ATTEMPT_NULLABLE:
        assert getattr(Attempt.model_validate(data), field) is None
    else:
        with pytest.raises(ValidationError):
            Attempt.model_validate(data)


@pytest.mark.parametrize("field", sorted(ExternalOperation.model_fields))
def test_external_operation_accepts_none_only_where_the_type_allows_it(field: str) -> None:
    data = _operation(**{field: None})
    if field in _OPERATION_NULLABLE:
        assert getattr(ExternalOperation.model_validate(data), field) is None
    else:
        with pytest.raises(ValidationError):
            ExternalOperation.model_validate(data)
