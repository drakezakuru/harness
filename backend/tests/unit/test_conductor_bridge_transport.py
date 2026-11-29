"""Offline transport safety only: not a durable command/deduplication proof."""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from swarmdeck.services import conductor, conductor_bridge, swarm_ops
from swarmdeck.wire.errors import ErrorCode, SwarmError

MESSAGES = [{"role": "user", "content": "synthetic input"}]
SECRET = "synthetic-sensitive-marker"


def install_provider(monkeypatch, outcome):
    """Real httpx request/response machinery, synthetic in-process upstream."""
    calls = []
    real_client = httpx.AsyncClient

    async def handle(request):
        body = json.loads(request.content)
        calls.append(body["model"])
        if len(calls) == 1:
            return await outcome(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "fallback reply"}}]})

    monkeypatch.setattr(
        conductor_bridge.httpx, "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    return calls


def make_chat():
    async def loader():
        return "chosen", ["chosen", "backup"]

    return conductor_bridge.bridge_chat(
        f"https://provider.invalid/{SECRET}", "env-default", api_key=SECRET,
        loader=loader, fallbacks=[("https://second.invalid/v1", "env-backup")],
    )


@pytest.mark.parametrize("failure", [
    httpx.ReadTimeout, httpx.WriteTimeout, httpx.ConnectTimeout,
    httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError, httpx.ProxyError,
])
async def test_accepted_then_transport_failure_never_dispatches_fallback(monkeypatch, caplog, failure):
    accepted = []

    async def outcome(request):
        accepted.append(request)
        raise failure(SECRET, request=request)

    calls = install_provider(monkeypatch, outcome)
    with pytest.raises(SwarmError) as caught:
        await make_chat()(MESSAGES)
    error = caught.value
    assert calls == ["chosen"] and len(accepted) == 1
    assert error.code is ErrorCode.operation_unknown and error.retryable is False
    assert error.field_errors[0].code == "transport_outcome_unknown"
    assert error.operation_id is None  # no fake durable receipt
    assert error.__cause__ is None and error.__suppress_context__
    assert SECRET not in str(error) + caplog.text
    assert SECRET not in error.to_dto(str(uuid.uuid4())).model_dump_json()


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.PoolTimeout])
async def test_proven_predispatch_failure_keeps_configured_fallback(monkeypatch, failure):
    async def outcome(request):
        raise failure(SECRET, request=request)

    calls = install_provider(monkeypatch, outcome)
    assert await make_chat()(MESSAGES) == "fallback reply"
    assert calls == ["chosen", "backup"]


@pytest.mark.parametrize("status", [401, 403, 404, 422, 429])
async def test_explicit_rejection_keeps_fallback(monkeypatch, caplog, status):
    async def outcome(request):
        return httpx.Response(status, text=SECRET)

    calls = install_provider(monkeypatch, outcome)
    assert await make_chat()(MESSAGES) == "fallback reply"
    assert calls == ["chosen", "backup"]
    assert SECRET not in caplog.text


@pytest.mark.parametrize("status", [301, 307, 400, 408, 409, 500, 502, 503, 504, 524])
async def test_ambiguous_http_result_never_dispatches_fallback(monkeypatch, status):
    async def outcome(request):
        return httpx.Response(status, text=SECRET)

    calls = install_provider(monkeypatch, outcome)
    with pytest.raises(SwarmError) as caught:
        await make_chat()(MESSAGES)
    assert calls == ["chosen"]
    assert caught.value.code is ErrorCode.operation_unknown
    assert caught.value.retryable is False
    assert caught.value.field_errors[0].code == "http_outcome_unknown"


@pytest.mark.parametrize("body", [
    b"not-json", b"null", b"[]", b"{}", b'{"choices": []}',
    b'{"choices": [{"message": {"content": null}}]}',
    b'{"choices": [{"message": {"content": 7}}]}',
    b'{"choices": [{"message": {"content": {}}}]}',
])
async def test_malformed_success_is_unknown_not_a_free_retry(monkeypatch, body):
    async def outcome(request):
        return httpx.Response(200, content=body)

    calls = install_provider(monkeypatch, outcome)
    with pytest.raises(SwarmError) as caught:
        await make_chat()(MESSAGES)
    assert calls == ["chosen"]
    assert caught.value.code is ErrorCode.operation_unknown and not caught.value.retryable
    assert caught.value.field_errors[0].code == "response_outcome_unknown"


@pytest.mark.parametrize("text", ["reply", ""])
async def test_valid_text_returns_once(monkeypatch, text):
    async def outcome(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})

    calls = install_provider(monkeypatch, outcome)
    assert await make_chat()(MESSAGES) == text
    assert calls == ["chosen"]


async def test_all_known_rejections_exhaust_configured_order_with_sanitized_reason(monkeypatch, caplog):
    calls = []

    async def post(self, url, *, json, headers):
        calls.append(json["model"])
        return httpx.Response(401, text=SECRET)

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with pytest.raises(SwarmError) as caught:
        await make_chat()(MESSAGES)
    assert calls == ["chosen", "backup", "env-backup"]
    assert caught.value.code is ErrorCode.dependency_unavailable
    assert caught.value.field_errors[0].code == "provider_rejected_http_401"
    assert caught.value.__cause__ is None
    assert SECRET not in str(caught.value) + caplog.text


async def test_cancellation_after_accept_does_not_dispatch_fallback(monkeypatch):
    async def outcome(request):
        raise asyncio.CancelledError()

    calls = install_provider(monkeypatch, outcome)
    with pytest.raises(asyncio.CancelledError):
        await make_chat()(MESSAGES)
    assert calls == ["chosen"]


async def test_concurrent_independent_requests_stop_each_own_fallback(monkeypatch):
    # There is intentionally no claim of command deduplication: ChatFn has no ID.
    calls = []
    both_entered = asyncio.Event()

    async def post(self, url, *, json, headers):
        calls.append(json["model"])
        if len(calls) == 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=2)
        raise httpx.ReadTimeout(SECRET)

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    chat = make_chat()
    results = await asyncio.gather(chat(MESSAGES), chat(MESSAGES), return_exceptions=True)
    assert calls == ["chosen", "chosen"]
    assert all(isinstance(result, SwarmError) and result.code is ErrorCode.operation_unknown for result in results)


@pytest.mark.parametrize("typed", [True, False])
async def test_post_message_preserves_unknown_and_real_operation_link(monkeypatch, typed):
    owner, session_id = uuid.uuid4(), uuid.uuid4()
    operation_id = str(uuid.uuid4())
    original = SwarmError(ErrorCode.operation_unknown, retryable=False, operation_id=operation_id)
    failure = original if typed else RuntimeError(SECRET)
    monkeypatch.setattr(conductor, "_session", AsyncMock(return_value=SimpleNamespace(archived_at=None)))
    monkeypatch.setattr(swarm_ops, "search_past_cases", AsyncMock(return_value=[]))
    added = []
    session = SimpleNamespace(
        scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [])),
        add=added.append, flush=AsyncMock(),
    )
    chat = AsyncMock(side_effect=failure)
    with pytest.raises(SwarmError) as caught:
        await conductor.post_message(session, chat, owner, session_id, "synthetic input")
    assert chat.await_count == 1 and len(added) == 1
    assert caught.value.code is ErrorCode.operation_unknown and not caught.value.retryable
    if typed:
        assert caught.value is original and caught.value.operation_id == operation_id
    else:
        assert caught.value.operation_id is None and caught.value.__cause__ is None
        assert SECRET not in str(caught.value)
    # The existing outer transaction still rolls this input back on failure;
    # durable input/intent preservation is NOT implemented by this safety slice.
