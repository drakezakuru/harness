"""services.tasks: чистые помощники — списки id, текст с защитой от секретов, ревизии, объекты."""

import uuid
from types import SimpleNamespace

import pytest
from pydantic import BaseModel, StrictInt

from swarmdeck.services import tasks
from swarmdeck.wire.errors import ErrorCode, SwarmError

SECRET = "sk-" + "a" * 40
A, B, C = (uuid.UUID(int=n) for n in (1, 2, 3))


def code_of(call, *args, **kwargs):
    with pytest.raises(SwarmError) as info:
        call(*args, **kwargs)
    return info.value


def test_uuid_list_sorts_accepts_text_and_refuses_duplicates_and_garbage():
    assert tasks._uuid_list([C, str(A), B]) == [A, B, C]
    assert tasks._uuid_list([]) == []
    assert code_of(tasks._uuid_list, [A, str(A)]).code == ErrorCode.validation_error
    assert code_of(tasks._uuid_list, [A, 5]).code == ErrorCode.validation_error
    assert code_of(tasks._uuid_list, 5).code == ErrorCode.validation_error  # не итерируемое


def test_text_is_validated_for_size_and_secrets():
    assert tasks._text("обычный текст") == "обычный текст"
    assert code_of(tasks._text, "x" * 4097).code == ErrorCode.payload_too_large
    assert tasks._text("x" * 4096) == "x" * 4096
    assert code_of(tasks._text, f"ключ {SECRET}")  # любой отказ защиты, текст не возвращается
    assert code_of(tasks._text, 5).code == ErrorCode.validation_error


def test_text_uses_the_given_adapter_limits():
    assert tasks._text("y" * 20000, tasks._GOAL_ADAPTER) == "y" * 20000
    assert code_of(tasks._text, "y" * (32 * 1024 + 1), tasks._GOAL_ADAPTER).code == ErrorCode.payload_too_large
    assert code_of(tasks._text, "s" * (16 * 1024 + 1), tasks._SUMMARY_ADAPTER).code == ErrorCode.payload_too_large


def test_safe_object_copies_mappings_and_refuses_secrets_and_non_mappings():
    source = {"a": 1}
    copy = tasks._safe_object(source)
    assert copy == source and copy is not source
    assert tasks._safe_object(None) == {}
    assert code_of(tasks._safe_object, [("a", 1)]).code == ErrorCode.validation_error
    assert code_of(tasks._safe_object, {"token": SECRET})


class Model(BaseModel):
    n: StrictInt


def test_validate_model_returns_the_model_or_a_wire_error():
    assert tasks._validate_model(Model, {"n": 3}).n == 3
    assert code_of(tasks._validate_model, Model, {"n": "3"}).code == ErrorCode.validation_error


@pytest.mark.parametrize("check", [tasks._check_revision, tasks._check_system_revision])
def test_revision_checks_accept_the_current_revision_and_report_the_actual_one_when_stale(check):
    row = SimpleNamespace(revision=7)
    check(row, "7")
    stale = code_of(check, row, "6")
    assert stale.code == ErrorCode.stale_revision and stale.current_revision == "7"


@pytest.mark.parametrize("check", [tasks._check_revision, tasks._check_system_revision])
@pytest.mark.parametrize("value", ["abc", "", "-1", "1.5", None, 7, "99999999999999999999999999"])
def test_revision_checks_refuse_malformed_expected_revisions(check, value):
    assert code_of(check, SimpleNamespace(revision=7), value).code in {ErrorCode.validation_error, ErrorCode.stale_revision}


def test_preempt_reason_prefix_is_stable_because_stored_reasons_depend_on_it():
    assert tasks.PREEMPT_REASON_PREFIX == "owner_preempt:"
