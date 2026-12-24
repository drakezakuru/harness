"""Real private PostgreSQL + synthetic bridge only; no real credentials/providers."""
from __future__ import annotations

import asyncio
import json
import uuid
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.crypto import fingerprint_secret
from swarmdeck.core.db import transaction
from swarmdeck.core.models.conductor_commands import ConductorCommand
from swarmdeck.core.models.credentials import CredentialRow, SourceRow
from swarmdeck.core.models.royal import ChatMessage, ChatSession
from swarmdeck.core.models.source_models import SourceModelRow
from swarmdeck.gateway.models import Secret
from swarmdeck.services import conductor
from swarmdeck.services import conductor_commands as commands
from swarmdeck.services.conductor_prepared import PreparedBridge
from swarmdeck.testing.gateway import completion, snapshot
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=9701)
BASE = "http://127.0.0.1:12046/v1"
MODEL = "synthetic/exact-model"
HMAC_KEY = b"h" * 32  # synthetic only


@pytest.fixture(autouse=True)
def recorded(recorded_events, monkeypatch):
    monkeypatch.setenv("SWARMDECK_BRIDGE_URLS", BASE)
    return recorded_events


@pytest.fixture
async def seeded(owner_sessionmaker):
    from swarmdeck.testing.runs import make_dispatch_ready

    await make_dispatch_ready(owner_sessionmaker, uuid.uuid4())
    sid, source_id, credential_id, policy = (uuid.uuid4() for _ in range(4))
    async with transaction(owner_sessionmaker) as s:
        s.add(ChatSession(id=sid, created_by=OWNER))
        s.add(CredentialRow(
            credential_id=credential_id, provider="synthetic", zone="owner", kind="bridge",
            label="synthetic", mask="", endpoint_policy_id=policy, manual_enabled=True, health="healthy",
            secret_ciphertext=b"synthetic", secret_nonce=b"n" * 12, crypto_version="synthetic", key_version=1,
            secret_hmac=fingerprint_secret("synthetic-key", HMAC_KEY), hmac_version=1,
        ))
        await s.flush()
        s.add(SourceRow(
            source_id=source_id, credential_id=credential_id, kind="bridge", base_url=BASE,
            endpoint_policy_id=policy, protocol="openai_chat", model_aliases=["synthetic-alias"],
            capabilities=["llm.paid"], manual_enabled=True, health="healthy", breaker="closed",
            input_price_usd_per_million=Decimal("2"), output_price_usd_per_million=Decimal("10"),
        ))
        await s.flush()
        s.add(SourceModelRow(source_id=source_id, alias="synthetic-alias", upstream_model=MODEL,
                             max_output_cap=4096, default_max_output=2000, enforces_max_tokens=True))
    return sid, source_id


def adapter(handler, *, enabled=True, model=MODEL, base=BASE):
    async def streaming_handler(request):
        response = await handler(request)
        if response.is_stream_consumed:
            # JSON helpers eagerly buffer bodies; emulate a real unread network
            # response so the production adapter exercises bounded aiter_raw.
            return httpx.Response(response.status_code, headers=response.headers, stream=httpx.ByteStream(response.content))
        return response

    return PreparedBridge(base, model, Secret("synthetic-key"), enabled=enabled, transport=httpx.MockTransport(streaming_handler),
                          hmac_key=HMAC_KEY, hmac_version=1)


async def submit(sm, bridge, sid, cid=None, **kw):
    return await commands.execute(sm, bridge, owner=OWNER, session_id=sid,
                                  command_id=cid or uuid.uuid4(), text=kw.pop("text", "synthetic input"), **kw)


async def test_intent_input_reserve_committed_before_send_and_same_id_replay(sessionmaker, owner_sessionmaker, seeded):
    sid, _ = seeded
    cid = uuid.uuid4()
    calls = []

    async def provider(request):
        calls.append(request)
        state = await snapshot(owner_sessionmaker)
        assert state["operations"][0].state == "dispatched"
        assert state["reservations"][0].state == "dispatched"
        async with transaction(owner_sessionmaker) as s:
            row = await s.get(ConductorCommand, (OWNER, cid))
            assert row.state == "dispatched"
            assert (await s.get(ChatMessage, row.input_message_id)).content == "synthetic input"
        return httpx.Response(200, json=completion(model=MODEL))

    bridge = adapter(provider)
    first = await submit(sessionmaker, bridge, sid, cid)
    second = await submit(sessionmaker, bridge, sid, cid)
    assert first == second and first["state"] == "succeeded"
    assert first["result"]["reply"] == "ответ" and len(calls) == 1
    command = json.loads(calls[0].content)
    assert command == {
        "model": MODEL, "messages": [{"role": "user", "content": "synthetic input"}], "stream": False,
    }
    state = await snapshot(owner_sessionmaker)
    assert state["operations"][0].state == "succeeded"
    assert state["reservations"][0].state == "settled"
    assert state["events"][0].cost_usd == Decimal("0.0004")
    assert state["attempts"][0].source_id == seeded[1]
    assert state["events"][0].source_id == seeded[1]
    assert state["events"][0].credential_id is not None
    async with transaction(sessionmaker) as s:
        row = await s.get(ConductorCommand, (OWNER, cid))
        assert row.source_snapshot["max_output_tokens"] == 2000
        assert "max_tokens" not in row.source_snapshot
        assert len((await s.scalars(select(ChatMessage).where(ChatMessage.session_id == sid))).all()) == 2
        assert await commands.get(s, OWNER, sid, cid) == first


@pytest.mark.parametrize("failure", ["timeout", "write", "500", "401", "missing_usage", "bad_text"])
async def test_unknown_retains_input_and_full_obligation_no_redispatch(sessionmaker, owner_sessionmaker, seeded, failure):
    sid, _ = seeded
    cid = uuid.uuid4()
    calls = []

    async def provider(request):
        calls.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("synthetic-sensitive", request=request)
        if failure == "write":
            raise httpx.WriteTimeout("synthetic-sensitive", request=request)
        if failure in {"500", "401"}:
            return httpx.Response(int(failure), text="synthetic-sensitive")
        body = completion(model=MODEL)
        if failure == "missing_usage":
            body.pop("usage")
        else:
            body["choices"][0]["message"]["content"] = None
        return httpx.Response(200, json=body)

    bridge = adapter(provider)
    result = await submit(sessionmaker, bridge, sid, cid)
    assert result["state"] == result["operation_state"] == "unknown"
    assert result["retryable"] is False and result["result"] is None
    assert await submit(sessionmaker, bridge, sid, cid) == result
    assert len(calls) == 1 and "synthetic-sensitive" not in str(result)
    state = await snapshot(owner_sessionmaker)
    assert state["reservations"][0].state == "uncertain"
    assert state["reservations"][0].upper_bound_usd > 0
    assert state["events"][0].cost_usd is None
    assert state["events"][0].tokens_in is None and state["events"][0].tokens_out is None


async def test_concurrent_same_command_dispatches_once(sessionmaker, seeded):
    sid, _ = seeded
    cid = uuid.uuid4()
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def provider(request):
        calls.append(request)
        entered.set()
        await asyncio.wait_for(release.wait(), 5)
        return httpx.Response(200, json=completion(model=MODEL))

    bridge = adapter(provider)
    first = asyncio.create_task(submit(sessionmaker, bridge, sid, cid))
    await asyncio.wait_for(entered.wait(), 5)
    second = await submit(sessionmaker, bridge, sid, cid)
    assert second["state"] == "dispatched"
    release.set()
    assert (await first)["state"] == "succeeded"
    assert len(calls) == 1


async def test_materialization_abort_retains_accounted_reply_and_resumes_without_network(sessionmaker, owner_sessionmaker, seeded, monkeypatch):
    sid, _ = seeded
    cid = uuid.uuid4()
    calls = []

    async def provider(request):
        calls.append(request)
        return httpx.Response(200, json=completion(model=MODEL))

    original = conductor.record_reply

    async def abort(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("synthetic transaction abort")

    bridge = adapter(provider)
    monkeypatch.setattr(conductor, "record_reply", abort)
    with pytest.raises(SwarmError) as failure:
        await submit(sessionmaker, bridge, sid, cid)
    assert not failure.value.retryable and failure.value.operation_id is not None
    async with transaction(owner_sessionmaker) as s:
        row = await s.get(ConductorCommand, (OWNER, cid))
        assert row.state == "received" and row.raw_reply == "ответ"
        assert (await s.get(ChatMessage, row.input_message_id)).content == "synthetic input"
        assert len((await s.scalars(select(ChatMessage).where(ChatMessage.session_id == sid))).all()) == 1
    assert (await snapshot(owner_sessionmaker))["operations"][0].state == "succeeded"
    monkeypatch.setattr(conductor, "record_reply", original)
    assert (await submit(sessionmaker, bridge, sid, cid))["state"] == "succeeded"
    assert len(calls) == 1


@pytest.mark.parametrize("mode", ["disabled", "missing", "price", "cap"])
async def test_configuration_blocked_is_durable_without_dispatch(sessionmaker, owner_sessionmaker, seeded, mode):
    sid, source_id = seeded
    cid = uuid.uuid4()
    calls = []

    async def provider(request):
        calls.append(request)
        raise AssertionError("must not dispatch")

    if mode in {"price", "cap"}:
        async with transaction(owner_sessionmaker) as s:
            if mode == "price":
                (await s.get(SourceRow, source_id)).input_price_usd_per_million = None
            else:
                (await s.get(SourceModelRow, (source_id, "synthetic-alias"))).enforces_max_tokens = False
    bridge = adapter(provider, enabled=mode != "disabled", model="not-the-model" if mode == "missing" else MODEL)
    result = await submit(sessionmaker, bridge, sid, cid)
    assert result["state"] == "configuration_blocked"
    assert result["operation_state"] == "prepared" and result["input_message_id"]
    assert await submit(sessionmaker, bridge, sid, cid) == result
    assert not calls and not (await snapshot(owner_sessionmaker))["reservations"]


async def test_command_payload_conflict_and_session_owner_bound_reads(sessionmaker, seeded):
    sid, _ = seeded
    cid = uuid.uuid4()
    await submit(sessionmaker, None, sid, cid)
    with pytest.raises(SwarmError) as caught:
        await submit(sessionmaker, None, sid, cid, text="changed")
    assert caught.value.code is ErrorCode.idempotency_conflict
    async with transaction(sessionmaker) as s:
        with pytest.raises(SwarmError) as caught:
            await commands.get(s, uuid.UUID(int=9702), sid, cid)
        assert caught.value.code is ErrorCode.not_found


@pytest.mark.parametrize("bad", [-1, True, 1.5, float("inf"), "10", None])
async def test_invalid_usage_never_settles_as_zero(sessionmaker, owner_sessionmaker, seeded, bad):
    sid, _ = seeded

    async def provider(request):
        import json
        body = completion(model=MODEL)
        body["usage"]["completion_tokens"] = bad
        return httpx.Response(200, content=json.dumps(body).encode())

    result = await submit(sessionmaker, adapter(provider), sid)
    assert result["state"] == "unknown"
    assert (await snapshot(owner_sessionmaker))["events"][0].cost_usd is None


@pytest.mark.parametrize("bad", ["total", "redirect", "oversize", "secret", "tool"])
async def test_response_integrity_failures_remain_unknown(sessionmaker, owner_sessionmaker, seeded, bad):
    sid, _ = seeded

    async def provider(request):
        if bad == "redirect":
            return httpx.Response(307, headers={"Location": "https://never.invalid"})
        if bad == "oversize":
            return httpx.Response(200, content=b"x" * (1024 * 1024 + 1))
        body = completion(model=MODEL)
        if bad == "total":
            body["usage"]["total_tokens"] = 999
        if bad == "secret":
            body["choices"][0]["message"]["content"] = "sk-" + "z" * 30
        if bad == "tool":
            body["choices"][0]["message"]["tool_calls"] = [{"arguments": "private"}]
        return httpx.Response(200, json=body)

    result = await submit(sessionmaker, adapter(provider), sid)
    assert result["state"] == "unknown"
    async with transaction(owner_sessionmaker) as s:
        row = await s.get(ConductorCommand, (OWNER, uuid.UUID(result["command_id"])))
        assert row.raw_reply is None and row.result is None


async def test_reasoning_and_envelope_not_persisted(sessionmaker, owner_sessionmaker, seeded):
    sid, _ = seeded

    async def provider(request):
        body = completion(model=MODEL)
        body["choices"][0]["message"]["reasoning_content"] = "private-reasoning-marker"
        body["private_metadata"] = "private-envelope-marker"
        return httpx.Response(200, json=body)

    result = await submit(sessionmaker, adapter(provider), sid)
    assert result["state"] == "succeeded"
    async with transaction(owner_sessionmaker) as s:
        row = await s.get(ConductorCommand, (OWNER, uuid.UUID(result["command_id"])))
        assert row.raw_reply == "ответ"
        assert "private-" not in str(row.result) + str(row.source_snapshot)


async def test_cancel_after_dispatch_retains_unknown_without_replay(sessionmaker, owner_sessionmaker, seeded):
    sid, _ = seeded
    entered = asyncio.Event()
    calls = []
    cid = uuid.uuid4()

    async def provider(request):
        calls.append(request)
        entered.set()
        await asyncio.Event().wait()

    bridge = adapter(provider)
    task = asyncio.create_task(submit(sessionmaker, bridge, sid, cid))
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    result = await submit(sessionmaker, bridge, sid, cid)
    assert result["state"] == "unknown" and len(calls) == 1
    assert (await snapshot(owner_sessionmaker))["reservations"][0].state == "uncertain"


@pytest.mark.parametrize("window", ["dispatch_before_commit", "dispatch_after_commit", "settlement_before_commit", "settlement_after_commit"])
async def test_transaction_failure_windows_never_redispatch(sessionmaker, owner_sessionmaker, seeded, monkeypatch, window):
    from contextlib import asynccontextmanager

    sid, _ = seeded
    cid = uuid.uuid4()
    calls = []
    original = commands.transaction
    count = 0
    fail_at = 2 if window.startswith("dispatch") else 3

    @asynccontextmanager
    async def fault(sm):
        nonlocal count
        count += 1
        current = count
        async with original(sm) as s:
            yield s
            if current == fail_at and window.endswith("before_commit"):
                raise RuntimeError("synthetic precommit failure")
        if current == fail_at and window.endswith("after_commit"):
            raise RuntimeError("synthetic lost commit acknowledgement")

    async def provider(request):
        calls.append(request)
        return httpx.Response(200, json=completion(model=MODEL))

    bridge = adapter(provider)
    monkeypatch.setattr(commands, "transaction", fault)
    with pytest.raises(SwarmError) as failure:
        await submit(sessionmaker, bridge, sid, cid)
    assert not failure.value.retryable and failure.value.operation_id is not None
    monkeypatch.setattr(commands, "transaction", original)
    async with transaction(owner_sessionmaker) as s:
        row = await s.get(ConductorCommand, (OWNER, cid))
        assert await s.get(ChatMessage, row.input_message_id) is not None
    state = await snapshot(owner_sessionmaker)
    if window == "dispatch_before_commit":
        assert not state["reservations"] and state["operations"][0].state == "prepared"
    elif window != "settlement_after_commit":
        assert state["reservations"][0].state == "dispatched"
        assert state["operations"][0].state == "dispatched"
        assert not state["events"]  # unknown, not a fabricated zero
    else:
        assert state["reservations"][0].state == "settled"
        assert row.state == "received"
    before = len(calls)
    await submit(sessionmaker, bridge, sid, cid)
    assert len(calls) == before
    if window == "settlement_before_commit":
        from datetime import timedelta

        from swarmdeck.services import paid_calls

        recovered = await paid_calls.recover_orphaned_dispatches(sessionmaker, older_than=timedelta(0))
        assert recovered == [state["attempts"][0].attempt_id]
        recovered_state = await snapshot(owner_sessionmaker)
        assert recovered_state["attempts"][0].source_id == seeded[1]
        assert recovered_state["events"][0].source_id == seeded[1]
        assert recovered_state["events"][0].cost_usd is None
        assert recovered_state["reservations"][0].state == "uncertain"
        assert len(calls) == before


async def test_ambiguous_mapping_and_wrong_session_no_network(sessionmaker, owner_sessionmaker, seeded):
    sid, source_id = seeded
    other_sid = uuid.uuid4()
    async with transaction(owner_sessionmaker) as s:
        s.add(ChatSession(id=other_sid, created_by=OWNER))
        s.add(SourceModelRow(source_id=source_id, alias="second-alias", upstream_model=MODEL,
                             max_output_cap=4096, default_max_output=2000))
    bridge = adapter(lambda request: pytest.fail("must not send"))
    cid = uuid.uuid4()
    result = await submit(sessionmaker, bridge, sid, cid)
    assert result["reason"] == "source_mapping_ambiguous"
    async with transaction(sessionmaker) as s:
        with pytest.raises(SwarmError) as caught:
            await commands.get(s, OWNER, other_sid, cid)
        assert caught.value.code is ErrorCode.not_found
    with pytest.raises(SwarmError) as caught:
        await submit(sessionmaker, bridge, other_sid, cid)
    assert caught.value.code is ErrorCode.idempotency_conflict


@pytest.mark.parametrize(("case", "reason"), [
    ("key", "credential_binding_mismatch"),
    ("version", "credential_fingerprint_version_mismatch"),
    ("missing", "credential_fingerprint_unavailable"),
    ("endpoint", "credential_scope_mismatch"),
    ("zone", "credential_scope_mismatch"),
])
async def test_binding_proof_is_required_without_decrypting_credentials(sessionmaker, owner_sessionmaker, seeded, case, reason):
    sid, source_id = seeded
    bridge = adapter(lambda request: pytest.fail("must not send"))
    if case == "key":
        bridge.key = Secret("different-synthetic-key")
    elif case == "version":
        bridge._hmac_version = 2
    elif case == "missing":
        bridge._hmac_key = None
    else:
        async with transaction(owner_sessionmaker) as s:
            source = await s.get(SourceRow, source_id)
            credential = await s.get(CredentialRow, source.credential_id)
            if case == "endpoint":
                credential.endpoint_policy_id = uuid.uuid4()
            else:
                credential.zone = "harvested"
    result = await submit(sessionmaker, bridge, sid)
    assert result["state"] == "configuration_blocked" and result["reason"] == reason
    assert "synthetic-key" not in str(result)
    assert not (await snapshot(owner_sessionmaker))["reservations"]


async def test_unapproved_endpoint_and_secret_input_never_send(sessionmaker, seeded, monkeypatch):
    sid, _ = seeded
    bridge = adapter(lambda request: pytest.fail("must not send"))
    monkeypatch.delenv("SWARMDECK_BRIDGE_URLS")
    assert (await submit(sessionmaker, bridge, sid))["reason"] == "bridge_endpoint_not_authorized"
    with pytest.raises(SwarmError) as caught:
        await submit(sessionmaker, bridge, sid, text="sk-" + "z" * 30)
    assert caught.value.code is ErrorCode.validation_error


async def test_cancel_while_reading_body_and_identity_immutability(sessionmaker, owner_sessionmaker, seeded):
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    sid, _ = seeded
    entered = asyncio.Event()
    cid = uuid.uuid4()

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            yield b'{"choices":'
            await asyncio.Event().wait()

    async def provider(request):
        return httpx.Response(200, stream=Body())

    bridge = adapter(provider)
    task = asyncio.create_task(submit(sessionmaker, bridge, sid, cid))
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    state = await snapshot(owner_sessionmaker)
    assert state["operations"][0].state == "unknown" and state["reservations"][0].state == "uncertain"
    with pytest.raises(DBAPIError):
        async with transaction(owner_sessionmaker) as s:
            await s.execute(text("UPDATE conductor_commands SET payload_hash = 'changed' WHERE command_id = :id"), {"id": cid})
    with pytest.raises(DBAPIError):
        async with transaction(owner_sessionmaker) as s:
            await s.execute(text("DELETE FROM conductor_commands WHERE command_id = :id"), {"id": cid})


@pytest.mark.parametrize("window", ["intent_ack", "dispatch_ack", "settlement_abort", "settlement_ack", "materialize_abort"])
async def test_actual_api_fault_returns_nonretryable_receipt_and_get_never_sends(sessionmaker, seeded, monkeypatch, window):
    from contextlib import asynccontextmanager

    sid, _ = seeded
    cid = str(uuid.uuid4())
    calls = []
    original = commands.transaction
    count = 0
    fail_at = {"intent_ack": 1, "dispatch_ack": 2, "settlement_abort": 3, "settlement_ack": 3, "materialize_abort": 4}[window]

    @asynccontextmanager
    async def fault(sm):
        nonlocal count
        count += 1
        current = count
        async with original(sm) as s:
            yield s
            if current == fail_at and window.endswith("abort"):
                raise RuntimeError("synthetic-sensitive")
        if current == fail_at and window.endswith("ack"):
            raise RuntimeError("synthetic-sensitive")

    async def provider(request):
        calls.append(request)
        return httpx.Response(200, json=completion(model=MODEL))

    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    app.state.conductor_prepared = adapter(provider)
    base = f"/api/v1/royal/sessions/{sid}/commands"
    body = {"command_id": cid, "text": "synthetic input"}
    monkeypatch.setattr(commands, "transaction", fault)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(base, json=body)
        assert response.status_code == 503
        error = response.json()["error"]
        assert error["retryable"] is False and error["operation_id"]
        assert error["field_errors"] == [{"field": "command_id", "code": "receipt_recovery_required"}]
        assert "synthetic-sensitive" not in response.text
        monkeypatch.setattr(commands, "transaction", original)
        before = len(calls)
        observed = await client.get(base + "/" + cid)
        assert observed.status_code == 200
        assert observed.json()["operation_id"] == error["operation_id"]
        assert observed.json()["command_id"] == cid
        if window in {"settlement_ack", "materialize_abort"}:
            assert observed.json()["state"] == "received" and observed.json()["operation_state"] == "succeeded"
        assert len(calls) == before
        replay = await client.post(base, json=body)
        assert replay.status_code == 200 and replay.json()["operation_id"] == error["operation_id"]
        assert len(calls) == before


@pytest.mark.parametrize("case", ["wrong_model", "missing_model", "length", "content_filter", "null_finish", "missing_finish", "extra_choice", "wrong_index", "bool_index", "wrong_role", "function_call", "empty_tools"])
async def test_exact_identity_and_terminal_completion_required_before_plan_launch(sessionmaker, owner_sessionmaker, seeded, case):
    import json

    from swarmdeck.core.models.royal import SwarmPlan

    sid, _ = seeded
    calls = []

    async def provider(request):
        calls.append(request)
        body = completion(model=MODEL)
        choice = body["choices"][0]
        choice["message"]["content"] = json.dumps({"reply": "launch", "plan": {
            "title": "synthetic", "goal": "synthetic", "agents": [{"role": "finder", "goal": "synthetic", "count": 1}],
        }})
        if case == "wrong_model":
            body["model"] = "another/model"
        elif case == "missing_model":
            body.pop("model")
        elif case in {"length", "content_filter"}:
            choice["finish_reason"] = case
        elif case == "null_finish":
            choice["finish_reason"] = None
        elif case == "missing_finish":
            choice.pop("finish_reason")
        elif case == "extra_choice":
            body["choices"].append(dict(choice))
        elif case == "wrong_index":
            choice["index"] = 1
        elif case == "bool_index":
            choice["index"] = False
        elif case == "wrong_role":
            choice["message"]["role"] = "user"
        elif case == "function_call":
            choice["message"]["function_call"] = {"name": "private", "arguments": "private"}
        elif case == "empty_tools":
            choice["message"]["tool_calls"] = []
        return httpx.Response(200, json=body)

    result = await submit(sessionmaker, adapter(provider), sid, confirm_mode="never")
    assert result["state"] == "unknown" and result["result"] is None and len(calls) == 1
    state = await snapshot(owner_sessionmaker)
    assert state["reservations"][0].state == "uncertain" and state["events"][0].cost_usd is None
    async with transaction(sessionmaker) as s:
        assert not (await s.scalars(select(SwarmPlan).where(SwarmPlan.session_id == sid))).all()
        assert len((await s.scalars(select(ChatMessage).where(ChatMessage.session_id == sid))).all()) == 1


async def test_compression_rejected_before_stream_consumption(sessionmaker, owner_sessionmaker, seeded):
    sid, _ = seeded
    consumed = []

    class Compressed(httpx.AsyncByteStream):
        async def __aiter__(self):
            consumed.append(True)
            yield b"compressed bytes must never be decoded"

    async def provider(request):
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=Compressed())

    result = await submit(sessionmaker, adapter(provider), sid)
    assert result["state"] == "unknown" and result["reason"] == "response_encoding_unsupported"
    assert not consumed
    assert (await snapshot(owner_sessionmaker))["reservations"][0].state == "uncertain"


async def test_api_required_id_and_reconciliation_read(sessionmaker, seeded):
    sid, _ = seeded
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    base = f"/api/v1/royal/sessions/{sid}/commands"
    cid = str(uuid.uuid4())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post(base, json={"text": "hello"})).status_code == 422
        result = await client.post(base, json={"command_id": cid, "text": "hello"})
        assert result.status_code == 200 and result.json()["state"] == "configuration_blocked"
        observed = await client.get(base + "/" + cid)
        assert observed.status_code == 200 and observed.json() == result.json()
        assert (await client.post(base, json={"command_id": cid, "text": "changed"})).status_code == 409
