"""Contract validation, cursor scoping and application registration."""

import base64
import uuid
from datetime import UTC, datetime

import httpx
import pytest
from pydantic import ValidationError

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import (
    DenyAllAuthenticator,
    FixedOwnerAuthenticator,
    FixedServiceAuthenticator,
)
from swarmdeck.services.inbox import _decode, _encode
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.inbox import InboxCounts, InboxRecord

OWNER = uuid.UUID(int=123)


def record():
    return InboxRecord(
        id="question:task:question", kind="question",
        source={"source": "question", "source_id": "question", "state": "open", "revision": None},
        context=[], target=None, title="Вопрос", text="Продолжать?", choices=[],
        created_at=datetime(2026, 10, 24, tzinfo=UTC), updated_at=None,
        expires_at=None, actions=[],
    )


def test_cursor_roundtrip_owner_filter_and_invalid_input():
    cursor = _encode(OWNER, "question", record())
    parsed = _decode(cursor, OWNER, "question")
    assert parsed.record_id == record().id
    assert parsed.created_at == record().created_at
    for value, owner, kind in [
        ("!!!", OWNER, "question"), ("", OWNER, "question"),
        (cursor, uuid.uuid4(), "question"), (cursor, OWNER, None),
        (base64.urlsafe_b64encode(b'{}').decode(), OWNER, "question"),
        ("a" * 2049, OWNER, "question"),
    ]:
        with pytest.raises(SwarmError) as exc:
            _decode(value, owner, kind)
        assert exc.value.code == ErrorCode.validation_error


def test_contract_preserves_unknowns_and_rejects_extra_fields_and_negative_counts():
    value = record().model_dump(mode="json")
    assert value["updated_at"] is None
    assert value["source"]["revision"] is None
    assert value["created_at"] == "2026-10-24T00:00:00Z"
    with pytest.raises(ValidationError):
        InboxRecord.model_validate({**value, "notification_preferences": {}})
    with pytest.raises(ValidationError):
        InboxCounts(question=-1, approval=0, claim_blocker=0)


async def test_route_is_registered_read_only_and_authenticated():
    app = create_app(None, DenyAllAuthenticator())
    # FastAPI may retain included routers as nested route objects.
    operations = app.openapi()["paths"]["/api/inbox"]
    assert set(operations) == {"get"}
    assert operations["get"]["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/InboxPage",
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        denied = await client.get("/api/inbox")
        assert denied.status_code == 401
        assert denied.json()["error"]["code"] == "unauthenticated"
    service_app = create_app(None, FixedServiceAuthenticator("test"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=service_app), base_url="http://test") as client:
        forbidden = await client.get("/api/inbox")
        assert forbidden.status_code == 403
        assert forbidden.json()["error"]["code"] == "forbidden"
    owner_app = create_app(None, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=owner_app), base_url="http://test") as client:
        invalid = await client.get("/api/inbox?kind=notifications")
        assert invalid.status_code == 422
        assert invalid.json()["error"]["code"] == "validation_error"
