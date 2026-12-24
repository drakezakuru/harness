"""Лимиты агента: CAS, границы, аудит, HTTP и резолвер с кэшем."""

import uuid

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.api.app import create_app
from swarmdeck.api.auth import AuthContext
from swarmdeck.core.db import transaction
from swarmdeck.services import agent_limits
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=77)


class OwnerAuth:
    async def authenticate(self, request):
        return AuthContext(principal_id=OWNER, principal_kind=PrincipalKind.owner, owner_id=OWNER)


async def test_set_limits_checks_bounds_revision_and_audits(sessionmaker):
    async with transaction(sessionmaker) as session:
        start = await agent_limits.get_limits(session)
        assert (start.max_steps, start.max_tokens, start.revision) == (None, None, 1)
        updated = await agent_limits.set_limits(session, max_steps=50, max_tokens=4096, expected_revision=1, actor_id=OWNER, correlation_id=uuid.uuid4())
        assert (updated.max_steps, updated.max_tokens, updated.revision) == (50, 4096, 2)
        same = await agent_limits.set_limits(session, max_steps=50, max_tokens=4096, expected_revision=2, actor_id=OWNER, correlation_id=uuid.uuid4())
        assert same.revision == 2
        audit = (await session.execute(text("SELECT action, after_state FROM audit_log WHERE entity_type = 'agent_limit_settings'"))).all()
        assert [(a.action, a.after_state) for a in audit] == [("agent_limits.changed", {"max_steps": 50, "max_tokens": 4096})]
    for kwargs, code in (
        ({"max_steps": 9, "max_tokens": None, "expected_revision": 2}, ErrorCode.validation_error),
        ({"max_steps": None, "max_tokens": 40000, "expected_revision": 2}, ErrorCode.validation_error),
        ({"max_steps": True, "max_tokens": None, "expected_revision": 2}, ErrorCode.validation_error),
        ({"max_steps": None, "max_tokens": None, "expected_revision": 1}, ErrorCode.stale_revision),
    ):
        async with transaction(sessionmaker) as session:
            with pytest.raises(SwarmError) as caught:
                await agent_limits.set_limits(session, actor_id=OWNER, correlation_id=uuid.uuid4(), **kwargs)
            assert caught.value.code is code


async def test_resolver_uses_db_over_env_and_caches(sessionmaker):
    now = [0.0]
    resolver = agent_limits.LimitsResolver(sessionmaker, env_steps=400, clock=lambda: now[0])
    assert await resolver.max_steps() == 400
    async with transaction(sessionmaker) as session:
        await agent_limits.set_limits(session, max_steps=20, max_tokens=None, expected_revision=1, actor_id=OWNER, correlation_id=uuid.uuid4())
    assert await resolver.max_steps() == 400  # кэш ещё живой
    now[0] = 31.0
    assert await resolver.max_steps() == 20
    # Legacy DB max_tokens remains a historical record, never an active provider limit.


async def test_http_get_and_patch(sessionmaker):
    app = create_app(sessionmaker, OwnerAuth())
    app.state.agent_env_max_steps, app.state.agent_env_max_tokens = 400, 8192
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        first = (await client.get("/api/settings/agent-limits")).json()
        assert first["effective_max_steps"] == 400 and first["max_steps"] is None and first["steps_range"] == [10, 5000]
        for value in (None, 0, 4096, "legacy", True):
            body = {"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": first["revision"],
                    "payload": {"max_steps": 123, "max_tokens": value}}
            done = await client.patch("/api/settings/agent-limits", json=body)
            assert done.status_code == 400, done.text
            assert done.json()["error"]["code"] == "unsupported_feature", done.text
            assert done.json()["error"]["field_errors"] == [{"field": "max_tokens", "code": "a20_unsupported_budget"}]
            assert (await client.get("/api/settings/agent-limits")).json() == first
        body = {"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": first["revision"], "payload": {"max_steps": 123}}
        done = await client.patch("/api/settings/agent-limits", json=body)
        assert done.status_code == 200, done.text
        assert (await client.get("/api/settings/agent-limits")).json()["effective_max_steps"] == 123
        bad = {**body, "command_id": str(uuid.uuid4()), "expected_revision": "2", "payload": {"max_steps": 3}}
        assert (await client.patch("/api/settings/agent-limits", json=bad)).status_code == 422


async def test_patch_steps_only_preserves_legacy_token_setting(sessionmaker):
    app = create_app(sessionmaker, OwnerAuth())
    async with transaction(sessionmaker) as session:
        first = await agent_limits.get_limits(session)
        await agent_limits.set_limits(
            session, max_steps=50, max_tokens=4096, expected_revision=first.revision,
            actor_id=OWNER, correlation_id=uuid.uuid4(),
        )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        first_snapshot = (await client.get("/api/settings/agent-limits")).json()
        body = {"schema_version": "0.2", "command_id": str(uuid.uuid4()),
                "expected_revision": first_snapshot["revision"], "payload": {"max_steps": 123}}
        updated = await client.patch("/api/settings/agent-limits", json=body)
        assert updated.status_code == 200, updated.text
        after = (await client.get("/api/settings/agent-limits")).json()
        assert after["max_steps"] == 123 and after["max_tokens"] == 4096
