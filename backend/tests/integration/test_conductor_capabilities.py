"""Readonly capability and explicit DB-only recovery; synthetic private PG only."""
from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select, text
from test_conductor_commands import BASE, MODEL, OWNER, adapter, submit
from test_conductor_commands import recorded as recorded_fixture
from test_conductor_commands import seeded as seeded_fixture

from swarmdeck.api.app import create_app
from swarmdeck.api.owner_login import CookieSessionAuthenticator
from swarmdeck.api.testing import DenyAllAuthenticator, FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.credentials import SourceRow
from swarmdeck.core.models.royal import ChatMessage, ChatSession, ConductorSettings
from swarmdeck.core.models.source_models import SourceModelRow
from swarmdeck.services import conductor, conductor_capabilities, conductor_commands, readiness
from swarmdeck.services.owner_sessions import OwnerSessions
from swarmdeck.testing.gateway import completion
from swarmdeck.wire.errors import SwarmError

pytestmark = pytest.mark.pg
recorded = recorded_fixture
seeded = seeded_fixture


def app_client(sm, bridge=None, auth=None):
    app = create_app(sm, auth or FixedOwnerAuthenticator(OWNER))
    app.state.conductor_prepared = bridge
    return app, httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test")


def metadata_adapter(enabled=False):
    # Intentionally has no secret, HMAC key, prepare, send or cap-setting method.
    return SimpleNamespace(enabled=enabled, base_url=BASE, default_model=MODEL)


async def test_capability_readonly_no_secret_access_and_no_effects(sessionmaker, seeded, monkeypatch):
    sid, source_id = seeded
    original = conductor_capabilities.snapshot

    async def checked(session, *args):
        assert (await session.execute(text("SHOW transaction_read_only"))).scalar_one() == "on"
        assert (await session.execute(text("SHOW transaction_isolation"))).scalar_one() == "repeatable read"
        return await original(session, *args)

    monkeypatch.setattr(conductor_capabilities, "snapshot", checked)
    _, client = app_client(sessionmaker, metadata_adapter())
    async with client:
        first = await client.get(f"/api/v1/royal/sessions/{sid}/chat-capabilities")
        again = await client.get(f"/api/v1/royal/sessions/{sid}/chat-capabilities")
    assert first.status_code == 200 and first.json() == again.json()
    view = first.json()
    assert view["schema_version"] == "1" and view["session_id"] == str(sid)
    assert view["supported"] and view["configured"] and not view["available"]
    assert view["state"] == "disabled" and view["reason"] == "activation_pending_review"
    assert view["configuration"]["status"] == "metadata_ready"
    assert view["configuration"]["source_id"] == str(source_id)
    assert view["credential_binding"] == "admission_required" and view["remote_verification"] == "not_checked"
    assert view["configuration"]["max_output_tokens"] == 2000
    assert "127.0.0.1" not in first.text and "secret_hmac" not in first.text and "credential_id" not in first.text
    async with transaction(sessionmaker) as s:
        for table in ("conductor_commands", "chat_messages", "external_operations", "budget_reservations", "usage_events"):
            assert (await s.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one() == 0


@pytest.mark.parametrize(("case", "reason"), [
    ("missing", "source_mapping_missing"), ("price", "price_unknown"),
    ("cap", "output_cap_unavailable"), ("output_default", "output_cap_unavailable"),
    ("readiness", "network_not_ready"), ("archived", "session_archived"),
])
async def test_capability_configuration_blocked(sessionmaker, owner_sessionmaker, seeded, monkeypatch, case, reason):
    sid, source_id = seeded
    bridge = metadata_adapter(enabled=True)
    if case == "missing":
        bridge.default_model = "not-exact"
    elif case == "readiness":
        async def expired(*args, **kwargs):
            return SimpleNamespace(valid=False)
        monkeypatch.setattr(readiness, "evaluate", expired)
    else:
        async with transaction(owner_sessionmaker) as s:
            if case == "price":
                (await s.get(SourceRow, source_id)).input_price_usd_per_million = None
            elif case == "cap":
                (await s.get(SourceModelRow, (source_id, "synthetic-alias"))).enforces_max_tokens = False
            elif case == "output_default":
                (await s.get(SourceModelRow, (source_id, "synthetic-alias"))).default_max_output = 0
            elif case == "archived":
                (await s.get(ChatSession, sid)).archived_at = datetime.now(UTC)
            else:
                s.add(SourceModelRow(source_id=source_id, alias="other", upstream_model=MODEL,
                                     max_output_cap=4096, default_max_output=2000))
    _, client = app_client(sessionmaker, bridge)
    async with client:
        response = await client.get(f"/api/v1/royal/sessions/{sid}/chat-capabilities")
    assert response.status_code == 200
    assert response.json()["state"] == "configuration_blocked" and response.json()["reason"] == reason
    assert not response.json()["available"]


async def test_capability_unavailable_eligible_revisions_and_authority(sessionmaker, owner_sessionmaker, seeded):
    sid, source_id = seeded
    app, client = app_client(sessionmaker)
    url = f"/api/v1/royal/sessions/{sid}/chat-capabilities"
    async with client:
        absent = (await client.get(url)).json()
        assert absent["state"] == "unavailable" and not absent["configured"]
        app.state.conductor_prepared = metadata_adapter(True)
        initial = (await client.get(url)).json()
        assert initial["configuration"]["max_output_tokens"] == 2000
        assert initial["state"] == "eligible" and initial["available"]
        async with transaction(owner_sessionmaker) as s:
            (await s.get(SourceRow, source_id)).price_revision += 1
            settings = await s.get(ConductorSettings, 1)
            settings.updated_at = datetime.now(UTC)
        latest = (await client.get(url)).json()
        assert latest["configuration"]["price_revision"] != initial["configuration"]["price_revision"]
        assert latest["configuration"]["settings_revision"] != initial["configuration"]["settings_revision"]
        assert (await client.get(f"/api/v1/royal/sessions/{uuid.uuid4()}/chat-capabilities")).status_code == 404
    _, foreign = app_client(sessionmaker, auth=FixedOwnerAuthenticator(uuid.uuid4()))
    async with foreign:
        assert (await foreign.get(url)).status_code == 404
    _, denied = app_client(sessionmaker, auth=DenyAllAuthenticator())
    async with denied:
        assert (await denied.get(url)).status_code in (401, 403)


async def test_capability_database_failure_not_disabled(sessionmaker, seeded, monkeypatch):
    async def fail(*args):
        raise RuntimeError("synthetic-private-db-detail")
    monkeypatch.setattr(conductor_capabilities, "snapshot", fail)
    _, client = app_client(sessionmaker, metadata_adapter())
    async with client:
        response = await client.get(f"/api/v1/royal/sessions/{seeded[0]}/chat-capabilities")
    assert response.status_code == 503 and "state" not in response.json()
    assert "synthetic-private-db-detail" not in response.text


async def received_command(sm, sid, monkeypatch):
    original = conductor.record_reply
    async def fail(*args, **kwargs):
        raise RuntimeError("synthetic materialization failure")
    async def provider(request):
        return httpx.Response(200, json=completion(model=MODEL))
    cid = uuid.uuid4()
    monkeypatch.setattr(conductor, "record_reply", fail)
    with pytest.raises(SwarmError):
        await submit(sm, adapter(provider), sid, cid)
    monkeypatch.setattr(conductor, "record_reply", original)
    return cid


async def test_materialize_concurrent_without_payload_or_adapter_and_succeeded_archive_replay(sessionmaker, owner_sessionmaker, seeded, monkeypatch):
    sid, _ = seeded
    cid = await received_command(sessionmaker, sid, monkeypatch)
    app, client = app_client(sessionmaker, object())  # cannot invoke any adapter
    base = f"/api/v1/royal/sessions/{sid}/commands/{cid}"
    async with client:
        before = (await client.get(base)).json()
        assert before["state"] == "received" and before["session_id"] == str(sid)
        first, second = await asyncio.gather(client.post(base + "/materialize"), client.post(base + "/materialize"))
        assert first.status_code == second.status_code == 200 and first.json() == second.json()
        assert first.json()["state"] == "succeeded"
        async with transaction(owner_sessionmaker) as s:
            (await s.get(ChatSession, sid)).archived_at = datetime.now(UTC)
        assert (await client.post(base + "/materialize")).json() == first.json()
    async with transaction(sessionmaker) as s:
        assert len((await s.scalars(select(ChatMessage).where(ChatMessage.session_id == sid))).all()) == 2


async def test_materialize_rollback_and_commit_ack_nonretryable(sessionmaker, seeded, monkeypatch):
    sid, _ = seeded
    cid = await received_command(sessionmaker, sid, monkeypatch)
    original = conductor_commands.transaction
    @asynccontextmanager
    async def fail_commit(sm):
        async with original(sm) as s:
            yield s
        raise RuntimeError("private ack failure")
    _, client = app_client(sessionmaker, object())
    base = f"/api/v1/royal/sessions/{sid}/commands/{cid}"
    original_record = conductor.record_reply
    async def abort(*args, **kwargs):
        await original_record(*args, **kwargs)
        raise RuntimeError("private rollback failure")
    async with client:
        before = (await client.get(base)).json()
        monkeypatch.setattr(conductor, "record_reply", abort)
        error = await client.post(base + "/materialize")
        assert error.status_code == 503 and error.json()["error"]["retryable"] is False
        assert error.json()["error"]["operation_id"] == before["operation_id"]
        assert (await client.get(base)).json()["state"] == "received"
        monkeypatch.setattr(conductor, "record_reply", original_record)
        monkeypatch.setattr(conductor_commands, "transaction", fail_commit)
        error = await client.post(base + "/materialize")
        assert error.status_code == 503 and error.json()["error"]["retryable"] is False
        assert error.json()["error"]["operation_id"] == before["operation_id"]
        monkeypatch.setattr(conductor_commands, "transaction", original)
        assert (await client.get(base)).json()["state"] == "succeeded"
        assert (await client.post(base + "/materialize")).json()["state"] == "succeeded"


async def test_materialize_scope_missing_unknown_and_csrf(sessionmaker, owner_sessionmaker, seeded, monkeypatch):
    sid, _ = seeded
    cid = await received_command(sessionmaker, sid, monkeypatch)
    other = uuid.uuid4()
    async with transaction(owner_sessionmaker) as s:
        s.add(ChatSession(id=other, created_by=OWNER))
    _, client = app_client(sessionmaker)
    base = f"/api/v1/royal/sessions/{sid}/commands/{cid}"
    async with client:
        assert (await client.post(f"/api/v1/royal/sessions/{other}/commands/{cid}/materialize")).status_code == 404
        assert (await client.post(f"/api/v1/royal/sessions/{sid}/commands/{uuid.uuid4()}/materialize")).status_code == 404
        assert (await client.post(f"/api/v1/royal/sessions/{sid}/commands/not-uuid/materialize")).status_code == 422
    _, foreign = app_client(sessionmaker, auth=FixedOwnerAuthenticator(uuid.uuid4()))
    async with foreign:
        assert (await foreign.post(base + "/materialize")).status_code == 404
    sessions = OwnerSessions(sessionmaker, owner_id=OWNER, csrf_key=b"c" * 32)
    issued = await sessions.login_trusted(client_key="synthetic", remember=False)
    _, cookie = app_client(sessionmaker, auth=CookieSessionAuthenticator(sessions))
    cookie.cookies.set("swarm_session", issued.token)
    async with cookie:
        assert (await cookie.get(base)).status_code == 200
        assert (await cookie.post(base + "/materialize")).status_code == 403
        assert (await cookie.post(base + "/materialize", headers={"X-CSRF-Token": issued.csrf_token, "Origin": "http://evil.invalid"})).status_code == 403
        assert (await cookie.post(base + "/materialize", headers={"X-CSRF-Token": issued.csrf_token})).status_code == 200
    async def timeout(request):
        raise httpx.ReadTimeout("synthetic")
    result = await submit(sessionmaker, adapter(timeout), sid)
    assert result["state"] == "unknown"
    assert await conductor_commands.materialize(sessionmaker, OWNER, sid, uuid.UUID(result["command_id"])) == result
    blocked = await submit(sessionmaker, None, sid)
    assert blocked["state"] == "configuration_blocked" and blocked["operation_state"] == "prepared"
    assert blocked["result"] is None and blocked["input_message_id"]
    assert await conductor_commands.materialize(sessionmaker, OWNER, sid, uuid.UUID(blocked["command_id"])) == blocked
    async with transaction(sessionmaker) as s:
        reserved = await s.execute(text("SELECT count(*) FROM budget_reservations r JOIN operation_attempts a USING (attempt_id) WHERE a.operation_id = :id"), {"id": uuid.UUID(blocked["operation_id"])})
        assert reserved.scalar_one() == 0


@pytest.mark.parametrize("mode", ["never", "smart", "always"])
@pytest.mark.parametrize("clear_first", [False, True])
async def test_archive_blocks_received_plan_materialization_and_duplicate_post(sessionmaker, owner_sessionmaker, seeded, monkeypatch, mode, clear_first):
    import json

    from swarmdeck.services import chat_history

    sid, _ = seeded
    cid = uuid.uuid4()
    original_record = conductor.record_reply
    async def abort(*args, **kwargs):
        raise RuntimeError("leave received")
    async def provider(request):
        body = completion(model=MODEL)
        body["choices"][0]["message"]["content"] = json.dumps({"reply": "plan", "plan": {
            "title": "synthetic", "goal": "synthetic", "agents": [{"role": "finder", "goal": "synthetic", "count": 1}],
        }})
        return httpx.Response(200, json=body)
    monkeypatch.setattr(conductor, "record_reply", abort)
    with pytest.raises(SwarmError):
        await submit(sessionmaker, adapter(provider), sid, cid, confirm_mode=mode)
    monkeypatch.setattr(conductor, "record_reply", original_record)
    original_require = chat_history.require_session
    waiting = asyncio.Event()
    async def observed(*args, **kwargs):
        if kwargs.get("lock"):
            waiting.set()
        return await original_require(*args, **kwargs)
    _, client = app_client(sessionmaker, object())
    base = f"/api/v1/royal/sessions/{sid}/commands/{cid}"
    async with client:
        before = (await client.get(base)).json()
        if clear_first:
            async with transaction(sessionmaker) as s:
                # Clear owns the session lock; recovery must wait for that commit.
                await conductor.clear_session(s, OWNER, sid)
                monkeypatch.setattr(chat_history, "require_session", observed)
                pending = asyncio.create_task(client.post(base + "/materialize"))
                await asyncio.wait_for(waiting.wait(), 5)
                assert not pending.done()
            response = await pending
            monkeypatch.setattr(chat_history, "require_session", original_require)
        else:
            async with transaction(owner_sessionmaker) as s:
                (await s.get(ChatSession, sid)).archived_at = datetime.now(UTC)
            response = await client.post(base + "/materialize")
        assert response.status_code == 409
        error = response.json()["error"]
        assert error["code"] == "state_conflict" and error["retryable"] is False
        assert error["operation_id"] == before["operation_id"]
        assert error["field_errors"] == [{"field": "command_id", "code": "archive_recovery_blocked"}]
        replay = await client.post(f"/api/v1/royal/sessions/{sid}/commands", json={
            "command_id": str(cid), "text": "synthetic input", "confirm_mode": mode,
        })
        assert replay.status_code == 409 and replay.json()["error"]["field_errors"] == error["field_errors"]
        assert (await client.get(base)).json() == before
    async with transaction(sessionmaker) as s:
        for table in ("tasks", "swarm_plans", "roy_job_specs"):
            assert (await s.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one() == 0
        saved = (await s.execute(text("SELECT state, raw_reply FROM conductor_commands WHERE command_id=:id"), {"id": cid})).one()
        assert saved.state == "received" and json.loads(saved.raw_reply)["plan"]
        assert before["operation_state"] == "succeeded"


@pytest.mark.parametrize("phase", ["prepared", "dispatched"])
async def test_materialize_incomplete_intent_never_transitions_or_calls_adapter(sessionmaker, seeded, monkeypatch, phase):
    sid, _ = seeded
    cid = uuid.uuid4()
    original = conductor_commands.transaction
    count = 0
    @asynccontextmanager
    async def lost_ack(sm):
        nonlocal count
        count += 1
        current = count
        async with original(sm) as s:
            yield s
        if current == (1 if phase == "prepared" else 2):
            raise RuntimeError("synthetic ack lost")
    monkeypatch.setattr(conductor_commands, "transaction", lost_ack)
    with pytest.raises(SwarmError):
        await submit(sessionmaker, adapter(lambda request: pytest.fail("must not dispatch")), sid, cid)
    monkeypatch.setattr(conductor_commands, "transaction", original)
    _, client = app_client(sessionmaker, object())
    base = f"/api/v1/royal/sessions/{sid}/commands/{cid}"
    async with client:
        before = (await client.get(base)).json()
        assert before["state"] == phase
        response = await client.post(base + "/materialize")
        assert response.status_code == 200 and response.json() == before
