"""services.journal: помощники — id, поля prompt-bundle запуска, защита от секретов в полях записи."""

import uuid

import pytest

from swarmdeck.services import journal
from swarmdeck.wire.errors import ErrorCode, SwarmError

SECRET = "sk-" + "a" * 40
BUNDLE = uuid.uuid4()


def error_of(call, *args, **kwargs):
    with pytest.raises(SwarmError) as info:
        call(*args, **kwargs)
    return info.value


def test_uuid_helper_passes_none_and_uuid_through_and_parses_text():
    value = uuid.uuid4()
    assert journal._uuid(None) is None and journal._uuid(value) is value and journal._uuid(str(value)) == value
    for bad in ("нет", 5, ""):
        assert error_of(journal._uuid, bad).code == ErrorCode.validation_error


def test_bundle_fields_of_an_empty_bundle_are_none():
    assert journal._bundle_fields(None) == (None, None)
    assert journal._bundle_fields({}) == (None, None)


@pytest.mark.parametrize(
    ("bundle", "expected"),
    [
        ({"prompt_bundle_id": str(BUNDLE), "prompt_bundle_revision": 3}, (BUNDLE, 3)),
        ({"id": str(BUNDLE), "revision": "7"}, (BUNDLE, 7)),  # короткие имена полей
        ({"prompt_bundle_id": str(BUNDLE)}, (BUNDLE, None)),
        ({"prompt_bundle_revision": 0}, (None, 0)),
        ({"prompt_bundle_id": str(BUNDLE), "id": str(uuid.uuid4()), "prompt_bundle_revision": 1}, (BUNDLE, 1)),  # полное имя главнее
    ],
)
def test_bundle_fields_read_both_spellings_and_prefer_the_full_one(bundle, expected):
    assert journal._bundle_fields(bundle) == expected


@pytest.mark.parametrize("bundle", [{"prompt_bundle_revision": True}, {"prompt_bundle_revision": "abc"}, {"prompt_bundle_revision": -1}, {"prompt_bundle_revision": [1]}, {"prompt_bundle_id": "не-uuid"}])
def test_bundle_fields_refuse_bad_revisions_and_ids(bundle):
    assert error_of(journal._bundle_fields, bundle).code == ErrorCode.validation_error


def test_no_secrets_checks_every_given_field_but_ignores_none():
    journal._no_secrets(summary="обычный итог", detail=None)
    assert error_of(journal._no_secrets, summary=f"ключ {SECRET}")
    assert error_of(journal._no_secrets, summary="ок", other={"nested": SECRET})
