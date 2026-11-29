"""services.credentials: проверки входа — актор, id, ревизия, метаданные без секретов."""

import uuid

import pytest

from swarmdeck.services import credentials
from swarmdeck.wire.errors import ErrorCode, SwarmError

SECRET = "sk-" + "a" * 40


def error_of(call, *args, **kwargs):
    with pytest.raises(SwarmError) as info:
        call(*args, **kwargs)
    return info.value


@pytest.mark.parametrize("actor", ["owner", "a" * 128, "панель"])
def test_actor_ids_up_to_128_chars_are_accepted(actor):
    credentials._require_actor(actor)


@pytest.mark.parametrize("actor", ["", "a" * 129, None, 5, SECRET])
def test_empty_long_non_text_or_secret_actors_are_refused(actor):
    assert error_of(credentials._require_actor, actor).code == ErrorCode.validation_error


def test_uuid_helper_names_the_failing_field():
    value = uuid.uuid4()
    assert credentials._uuid(value, "credential_id") == value and credentials._uuid(str(value), "x") == value
    for bad in ("нет", None, 5, ""):
        error = error_of(credentials._uuid, bad, "credential_id")
        assert error.code == ErrorCode.validation_error and error.field_errors[0].field == "credential_id"


@pytest.mark.parametrize(("raw", "expected"), [("0", 0), ("12", 12), (3, 3)])
def test_revision_helper_accepts_non_negative_numbers(raw, expected):
    assert credentials._revision(raw) == expected


@pytest.mark.parametrize("raw", ["-1", "x", "", -2, True, 1.5, None])
def test_revision_helper_refuses_everything_else(raw):
    error = error_of(credentials._revision, raw)
    assert error.code == ErrorCode.validation_error and error.field_errors[0].field == "expected_revision"


def test_metadata_with_a_secret_is_refused_and_clean_metadata_passes():
    credentials._validate_metadata({"label": "Основной", "note": "без секретов"})
    assert error_of(credentials._validate_metadata, {"label": f"ключ {SECRET}"}).code == ErrorCode.validation_error
