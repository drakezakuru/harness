"""Versioned paging tokens and backwards compatible message fields."""

import base64
import json
import uuid
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from swarmdeck.services.chat_history import decode_cursor, encode_cursor, page_size
from swarmdeck.wire.chat_history import MessagePage, SessionUpdate
from swarmdeck.wire.errors import ErrorCode, SwarmError


def test_cursor_round_trip_and_scope():
    at, row_id = datetime(2026, 10, 24, 12, 30, 0, 123456, UTC), uuid.uuid4()
    token = encode_cursor("messages:owner:session", at, row_id)
    assert decode_cursor(token, "messages:owner:session") == (at, row_id)
    for scope in ("messages:other:session", "messages:owner:other", "sessions:owner:active"):
        with pytest.raises(SwarmError) as exc:
            decode_cursor(token, scope)
        assert exc.value.code == ErrorCode.validation_error


@pytest.mark.parametrize("raw", ["!", "", "x" * 2049, "bnVsbA", "e30", "W10"])
def test_malformed_cursor_is_validation_error(raw):
    with pytest.raises(SwarmError):
        decode_cursor(raw, "scope")


@pytest.mark.parametrize("value", [
    [2, "scope", "2026-10-24T00:00:00+00:00", str(uuid.uuid4())],
    [True, "scope", "2026-10-24T00:00:00+00:00", str(uuid.uuid4())],
    [1, "scope", "2026-10-24T00:00:00", str(uuid.uuid4())],
    [1, "scope", "2026-10-24T00:00:00+00:00", "bad-id"],
    [1, "scope", "2026-10-24T00:00:00+00:00", 5],
    [1, "scope", {}, str(uuid.uuid4())],
])
def test_invalid_token_payload(value):
    token = base64.urlsafe_b64encode(json.dumps(value).encode()).decode()
    with pytest.raises(SwarmError):
        decode_cursor(token, "scope")


@pytest.mark.parametrize("limit", [0, -1, 101, True, "50"])
def test_page_bounds(limit):
    with pytest.raises(SwarmError):
        page_size(limit)
    assert page_size(1) == 1 and page_size(100) == 100


def test_wire_keeps_legacy_message_fields_and_adds_metadata():
    page = MessagePage.model_validate({
        "messages": [{"id": str(uuid.uuid4()), "author": "owner", "content": "idea", "plan": None,
                      "created_at": "2026-10-24T00:00:00+00:00"}],
        "more": False, "next_cursor": None,
    })
    assert page.messages[0].content == "idea"
    assert page.messages[0].created_at.tzinfo is not None
    assert not page.more and page.next_cursor is None
    assert SessionUpdate(title="Новая тема", archived=False).archived is False
    with pytest.raises(ValidationError):
        SessionUpdate(title="x" * 201)
    with pytest.raises(ValidationError):
        SessionUpdate(created_by=str(uuid.uuid4()))
