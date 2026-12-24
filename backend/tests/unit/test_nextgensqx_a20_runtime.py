"""A20 backend wire proof at in-memory boundaries; no deployment or live calls."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from swarmdeck.api.auth import AuthContext
from swarmdeck.config import ConfigError, Settings, load_settings
from swarmdeck.gateway import bridge_probe, chat, pricing
from swarmdeck.gateway.active import ActiveCalls
from swarmdeck.gateway.relay import Gateway, JsonResult
import swarmdeck.runtime.harness as runtime_module
from swarmdeck.runtime.harness import HarnessActuator
from swarmdeck.services import harness_runtime, paid_calls, readiness, verification
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.testing.gateway import paid_spec, source_of
from swarmdeck.wire.errors import ErrorCode, SwarmError


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))


async def test_actuator_sends_no_token_cap(tmp_path, monkeypatch):
    bodies = []
    run_id = uuid4()

    class FakeGateway:
        async def chat(self, **kwargs):
            bodies.append(json.loads(kwargs["raw_body"]))
            return JsonResult(body=json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode(), headers={})

    class Resolver:
        async def resolve(self, role, important):
            return "native-default"

    async def budget_gate(_session, _owner):
        return None

    @asynccontextmanager
    async def no_db(_sessionmaker):
        yield None

    monkeypatch.setattr(runtime_module, "transaction", no_db)
    monkeypatch.setattr(harness_runtime, "owner_budget_gate", budget_gate)
    store = SimpleNamespace(root=tmp_path / "store")
    store.root.mkdir()
    actuator = HarnessActuator(None, FakeGateway(), store, tmp_path / "runs", Resolver())
    prepared = SimpleNamespace(owner_id=uuid4(), model_override=None, role="builder", important=False, run_id=run_id)

    reply = await actuator._call_model(prepared, "not-a-secret", None, [{"role": "user", "content": "x"}], 7)
    assert reply.text == "ok"
    assert "max_tokens" not in bodies[0] and "max_completion_tokens" not in bodies[0]
    assert bodies[0]["messages"] == [{"role": "user", "content": "x"}]
    with pytest.raises(TypeError):
        HarnessActuator(None, FakeGateway(), store, tmp_path / "runs", Resolver(), max_tokens=2048)


async def test_settings_absence_valid_and_explicit_legacy_value_is_typed_error():
    assert "agent_max_tokens" not in Settings.__dataclass_fields__
    for value in ("off", "null", "0", "2048", ""):
        with pytest.raises(ConfigError, match="A20") as caught:
            load_settings({"SWARMDECK_AGENT_MAX_TOKENS": value})
        assert "удалите" in str(caught.value) and "seconds" in str(caught.value)


@pytest.mark.parametrize("field", ["max_tokens", "max_completion_tokens"])
@pytest.mark.parametrize("value", [None, 0, 2048, "off"])
def test_gateway_rejects_legacy_cap_including_null(field, value):
    raw = json.dumps({"model": "m", "messages": [{"role": "user", "content": "x"}], field: value}).encode()
    with pytest.raises(SwarmError) as caught:
        chat.parse_chat_request(raw)
    assert caught.value.code is ErrorCode.unsupported_feature
    assert [f.code for f in caught.value.field_errors] == ["a20_unsupported_budget"]


def bounded_gateway(monkeypatch, captured):
    gateway = Gateway.__new__(Gateway)
    gateway.registry = ActiveCalls()
    gateway._resolver = None
    gateway._sleep = asyncio.sleep
    sent = []

    async def in_transaction(callback):
        return await callback(None)

    async def pin(source):
        return None

    async def send(ad, call, body, stream, headers):
        sent.append(json.loads(body))
        gateway.registry.discard(call)
        return JsonResult(b'{}', {})

    async def admit(_session, **kwargs):
        captured.update(kwargs)
        operation = SimpleNamespace(operation_id=uuid4(), revision=1, state="prepared")
        return SimpleNamespace(
            created=True, reservation=object(), operation=operation,
            attempt=SimpleNamespace(attempt_id=uuid4()),
        )

    async def settle_success(_session, attempt_id, **kwargs):
        captured.setdefault("settlements", []).append(kwargs)
        return SimpleNamespace(changed=True)

    async def ready(_session):
        return None

    monkeypatch.setattr(gateway, "_in_txn", in_transaction)
    monkeypatch.setattr(gateway, "_pin", pin)
    monkeypatch.setattr(gateway, "_send", send)
    monkeypatch.setattr(paid_calls, "admit", admit)
    async def dispatched(*args, **kwargs):
        return None

    monkeypatch.setattr(paid_calls, "dispatch", dispatched)
    monkeypatch.setattr(paid_calls, "settle_success", settle_success)
    monkeypatch.setattr(readiness, "require_ready", ready)
    return gateway, sent


async def test_paid_reserve_and_fixed_fee_survive_without_a_wire_cap(monkeypatch):
    spec = paid_spec(default_max_output=256, fixed_fee_usd=Decimal("0.001"))
    captured = {}
    gateway, sent = bounded_gateway(monkeypatch, captured)
    source = source_of(spec, base_url="http://127.0.0.1:1/v1")
    owner = uuid4()
    auth = AuthContext(
        principal_id=owner, principal_kind=PrincipalKind.owner, owner_id=owner,
        capability_refs=("llm.paid", "llm.free"),
    )
    request = chat.parse_chat_request(json.dumps({
        "model": spec.alias, "messages": [{"role": "user", "content": "x"}],
    }).encode())
    result = await gateway._attempt(
        source, spec, request, auth=auth, run_token=None,
        idempotency_key=uuid4(), correlation_id="a20-test", retry_of=None,
    )
    assert isinstance(result, JsonResult)
    body = sent[0]
    assert "max_tokens" not in body and "max_completion_tokens" not in body
    expected = pricing.upper_bound_usd(spec, input_bytes=len(chat.encode(body)), max_output_tokens=256)
    assert expected is not None and expected > Decimal("0.001")
    assert captured["upper_bound_usd"] == expected
    with pytest.raises(TypeError):
        await gateway.verify_call(source, spec, messages=[], owner_id=owner, logical_key="legacy", max_tokens=64)


async def test_verification_probe_budget_is_metadata_not_wire_limit(monkeypatch):
    spec = paid_spec(default_max_output=128, fixed_fee_usd=Decimal("0.01"))
    captured = {}
    gateway, sent = bounded_gateway(monkeypatch, captured)
    source = source_of(spec, base_url="http://127.0.0.1:1/v1")
    raw = await gateway.verify_call(
        source, spec, messages=[{"role": "user", "content": "Reply OK."}],
        owner_id=uuid4(), logical_key="verification-a20",
    )
    assert raw == b'{}' and "max_tokens" not in sent[0] and "max_completion_tokens" not in sent[0]
    expected = pricing.upper_bound_usd(spec, input_bytes=len(chat.encode(sent[0])), max_output_tokens=128)
    assert expected is not None and expected > Decimal("0.01")
    assert captured["upper_bound_usd"] == expected
    assert "PROBE_MAX_TOKENS" not in verification.__dict__


async def test_bridge_probe_transports_no_token_cap():
    from swarmdeck.gateway.models import Secret
    bodies = []
    async def fake_handler(request):
        bodies.append(json.loads(request.content))
        import httpx
        return httpx.Response(200, json={"model": "synthetic", "choices": [{"message": {"content": "ok"}}]})
    import httpx
    transport = httpx.MockTransport(fake_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        result = await bridge_probe.probe_generation(
            "http://127.0.0.1:12040/v1", model="synthetic", api_key=Secret("synthetic"), client=client
        )
    assert result.ok
    (body,) = bodies
    assert "max_tokens" not in body and "max_completion_tokens" not in body
    assert set(body) == {"model", "messages", "stream"}


async def test_verification_body_excludes_cap(monkeypatch):
    captured = {}
    async def fake_verify(*args, **kwargs):
        captured.update(kwargs)
        return b'{"choices": [{"message": {"content": "ok"}}]}'
    class FakeGateway:
        verify_call = fake_verify
    spec = paid_spec(default_max_output=128)
    await verification._probe(
        FakeGateway(), source_of(spec, base_url="http://127.0.0.1:1/v1"), spec,
        SimpleNamespace(owner_id=uuid4(), request_id=uuid4()), name="protocol", prompt="Reply ok"
    )
    assert "max_tokens" not in captured and "max_completion_tokens" not in captured


async def test_direct_server_producers_omit_caps(monkeypatch):
    from unittest.mock import AsyncMock

    import httpx

    from swarmdeck.core.crypto import fingerprint_secret
    from swarmdeck.gateway.models import CredentialPin, Secret, SourceConfig
    import swarmdeck.services.conductor_bridge as conductor_bridge
    from swarmdeck.services.conductor_prepared import PreparedBridge
    from swarmdeck.services.telegram_author import GatewayAuthor

    sent = []

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, _url, **kwargs):
            sent.append(kwargs["json"])
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr(conductor_bridge, "httpx", SimpleNamespace(AsyncClient=lambda **kwargs: Client()))
    messages = [{"role": "user", "content": "synthetic"}]
    assert await conductor_bridge.bridge_chat("http://127.0.0.1:1/v1", "m")(messages) == "ok"
    assert sent == [{"model": "m", "messages": messages}]
    with pytest.raises(TypeError):
        conductor_bridge.bridge_chat("http://127.0.0.1:1/v1", "m", max_tokens=2000)

    class Chat:
        async def chat(self, **kwargs):
            sent.append(json.loads(kwargs["raw_body"]))
            return JsonResult(json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode(), {})

    assert await GatewayAuthor(None, Chat()).complete(
        None, "synthetic-run", "m", "system", "prompt", uuid4()
    ) == "ok"
    assert sent[-1] == {
        "model": "m", "messages": [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "prompt"},
        ], "stream": False,
    }

    import sys
    # Both image libraries and network I/O are substituted; this exercises only the request builder/parser.
    monkeypatch.setitem(sys.modules, "cv2", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "numpy", SimpleNamespace())
    from swarmdeck.lib.captcha import slider_solver

    monkeypatch.setattr(slider_solver, "make_vlm_image", lambda _raw: b"synthetic-png")
    for name, value in (("VLM_API_BASE", "http://127.0.0.1:1/v1"), ("VLM_API_KEY", "synthetic"), ("VLM_MODEL", "m")):
        monkeypatch.setenv(name, value)

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return b'{"choices": [{"message": {"content": "{\\"x\\": 42}"}}]}'

    def capture(request, *, timeout):
        assert timeout == 90
        sent.append(json.loads(request.data))
        return Response()

    monkeypatch.setattr(slider_solver.urllib.request, "urlopen", capture)
    assert slider_solver.vlm_find_gap(b"synthetic") == (42, 0.8)
    assert sent[-1] == {
        "model": "m", "messages": [{"role": "user", "content": [
            {"type": "text", "text": slider_solver.VLM_PROMPT},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,c3ludGhldGljLXBuZw=="}},
        ]}],
    }

    spec = paid_spec(default_max_output=2000, max_output_cap=4096)
    source_id, credential_id, policy_id = uuid4(), uuid4(), uuid4()
    source = SimpleNamespace(
        source_id=source_id, revision=1, price_revision=1, manual_enabled=True,
        protocol="openai_chat", kind="bridge", health="healthy", breaker="closed",
        model_aliases=[spec.alias], capabilities=["llm.paid"], endpoint_policy_id=policy_id,
        input_price_usd_per_million=Decimal("2"), output_price_usd_per_million=Decimal("10"),
    )
    credential = SimpleNamespace(
        credential_id=credential_id, revision=1, secret_version=1, endpoint_policy_id=policy_id,
        hmac_version=1, secret_hmac=fingerprint_secret("synthetic", b"h" * 32),
        manual_enabled=True, health="healthy", zone="owner", expires_at=None,
    )
    row = SimpleNamespace(
        enabled=True, upstream_model=spec.upstream_model, alias=spec.alias,
        enforces_max_tokens=True, max_output_cap=4096, default_max_output=2000,
    )

    class Session:
        execute = AsyncMock(return_value=SimpleNamespace(all=lambda: [(source, credential, row)]))

    config = SourceConfig(
        source_id=source_id, revision=1, price_revision=1, name="synthetic",
        base_url="http://127.0.0.1:12046/v1", models={spec.alias: spec},
        credential=CredentialPin(credential_id, 1, 1, policy_id),
    )
    monkeypatch.setattr("swarmdeck.services.conductor_prepared._config", lambda *rows: config)
    monkeypatch.setenv("SWARMDECK_BRIDGE_URLS", config.base_url)
    target = await PreparedBridge(
        config.base_url, spec.upstream_model, Secret("synthetic"), enabled=True,
        hmac_key=b"h" * 32, hmac_version=1,
    ).prepare(Session(), None, messages)
    assert target.body == {"model": spec.upstream_model, "messages": messages, "stream": False}
    assert target.snapshot()["max_output_tokens"] == 2000
    assert pricing.upper_bound_usd(
        spec, input_bytes=len(chat.encode(target.body)), max_output_tokens=spec.default_max_output,
    ) > Decimal("0.02")

    async def observed_response(request):
        assert json.loads(request.content) == target.body
        response = httpx.Response(200, json={
            "model": spec.upstream_model,
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "observed output"}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 2001, "total_tokens": 2021},
        })
        return httpx.Response(response.status_code, headers=response.headers, stream=httpx.ByteStream(response.content))

    received = await PreparedBridge(
        config.base_url, spec.upstream_model, Secret("synthetic"), enabled=True,
        transport=httpx.MockTransport(observed_response), hmac_key=b"h" * 32, hmac_version=1,
    ).send(target, uuid4())
    # Actual usage remains accountable and sane; it is not a requested output-length invariant.
    assert received.text == "observed output"
    assert received.usage.tokens_in == 20 and received.usage.tokens_out == 2001
    with pytest.raises(TypeError):
        PreparedBridge(config.base_url, spec.upstream_model, Secret("synthetic"), max_tokens=2000)


@pytest.mark.parametrize(
    "field",
    [
        "max_tokens", "max_completion_tokens", "max_output_tokens",
        "maxTokens", "maxCompletionTokens", "maxOutputTokens", "max_completionTokens",
        "MAX-TOKENS", "max-completion-tokens", "Max_Output_Tokens",
    ],
)
@pytest.mark.parametrize("value", [None, 0, 4096, "legacy", True])
async def test_agent_limits_rejects_legacy_raw_field_before_persistence(monkeypatch, field, value):
    from fastapi import Request
    from swarmdeck.api.routes import agent_limits

    raw = json.dumps({
        "schema_version": "0.2", "command_id": str(uuid4()), "expected_revision": "1",
        "payload": {"max_steps": 50, field: value},
    }).encode()
    received = False

    async def receive():
        nonlocal received
        if received:
            return {"type": "http.disconnect"}
        received = True
        return {"type": "http.request", "body": raw}

    request = Request({
        "type": "http", "method": "PATCH", "path": "/api/settings/agent-limits",
        "headers": [(b"content-type", b"application/json")],
        "app": SimpleNamespace(state=SimpleNamespace()),
    }, receive)
    request.state.correlation_id = str(uuid4())
    owner = uuid4()
    auth = AuthContext(principal_id=owner, principal_kind=PrincipalKind.owner, owner_id=owner)

    async def forbidden_persistence(*args, **kwargs):
        pytest.fail("legacy field reached the command/persistence boundary")

    monkeypatch.setattr(agent_limits, "execute", forbidden_persistence)
    with pytest.raises(SwarmError) as caught:
        await agent_limits.patch_agent_limits(request, auth)
    assert caught.value.code is ErrorCode.unsupported_feature
    assert [(item.field, item.code) for item in caught.value.field_errors] == [(field, "a20_unsupported_budget")]


async def test_agent_limits_rejects_nested_legacy_raw_fields_before_persistence(monkeypatch):
    from fastapi import Request
    from swarmdeck.api.routes import agent_limits

    raw = json.dumps({
        "schema_version": "0.2", "command_id": str(uuid4()), "expected_revision": "1",
        "payload": {"max_steps": 50, "echo_metadata": [{"deeper": {"maxOutputTokens": None}}]},
        "echo_metadata": {"max_completionTokens": None},
    }).encode()
    received = False

    async def receive():
        nonlocal received
        if received:
            return {"type": "http.disconnect"}
        received = True
        return {"type": "http.request", "body": raw}

    request = Request({
        "type": "http", "method": "PATCH", "path": "/api/settings/agent-limits",
        "headers": [(b"content-type", b"application/json")],
        "app": SimpleNamespace(state=SimpleNamespace()),
    }, receive)
    request.state.correlation_id = str(uuid4())
    owner = uuid4()
    auth = AuthContext(principal_id=owner, principal_kind=PrincipalKind.owner, owner_id=owner)

    async def forbidden_persistence(*args, **kwargs):
        pytest.fail("nested legacy field reached the command/persistence boundary")

    monkeypatch.setattr(agent_limits, "execute", forbidden_persistence)
    with pytest.raises(SwarmError) as caught:
        await agent_limits.patch_agent_limits(request, auth)
    assert caught.value.code is ErrorCode.unsupported_feature
    assert [(item.field, item.code) for item in caught.value.field_errors] == [
        ("echo_metadata[0].deeper.maxOutputTokens", "a20_unsupported_budget")
    ]


async def test_agent_limits_raw_steps_only_payload_is_accepted_without_legacy_null(monkeypatch):
    from fastapi import Request
    from swarmdeck.api.routes import agent_limits

    raw = json.dumps({
        "schema_version": "0.2", "command_id": str(uuid4()), "expected_revision": "1",
        "payload": {"max_steps": 50},
    }).encode()
    delivered = False

    async def receive():
        nonlocal delivered
        if delivered:
            return {"type": "http.disconnect"}
        delivered = True
        return {"type": "http.request", "body": raw}

    request = Request({
        "type": "http", "method": "PATCH", "path": "/api/settings/agent-limits",
        "headers": [(b"content-type", b"application/json")],
        "app": SimpleNamespace(state=SimpleNamespace()),
    }, receive)
    request.state.correlation_id = str(uuid4())
    owner = uuid4()
    auth = AuthContext(principal_id=owner, principal_kind=PrincipalKind.owner, owner_id=owner)
    received_payloads = []

    async def capture(*args, **kwargs):
        received_payloads.append(kwargs["payload"].model_dump(mode="json"))
        return {"accepted": True}

    monkeypatch.setattr(agent_limits, "execute", capture)
    assert await agent_limits.patch_agent_limits(request, auth) == {"accepted": True}
    assert received_payloads == [{"max_steps": 50}]


@pytest.mark.parametrize(
    "extra",
    [
        {"echo_metadata": {"maxTokens": None}},
        {"deeper": [{"max-completion-tokens": 0}]},
        {"Max_Output_Tokens": None},
    ],
)
async def test_agent_limits_rejects_envelope_metadata_aliases_before_schema(monkeypatch, extra):
    from fastapi import Request
    from swarmdeck.api.routes import agent_limits

    raw = json.dumps({
        "schema_version": "0.2", "command_id": str(uuid4()), "expected_revision": "1",
        "payload": {"max_steps": 50}, "echo_metadata": extra,
    }).encode()
    received = False

    async def receive():
        nonlocal received
        if received:
            return {"type": "http.disconnect"}
        received = True
        return {"type": "http.request", "body": raw}

    request = Request({
        "type": "http", "method": "PATCH", "path": "/api/settings/agent-limits",
        "headers": [(b"content-type", b"application/json")],
        "app": SimpleNamespace(state=SimpleNamespace()),
    }, receive)
    request.state.correlation_id = str(uuid4())
    owner = uuid4()
    auth = AuthContext(principal_id=owner, principal_kind=PrincipalKind.owner, owner_id=owner)

    async def forbidden_persistence(*args, **kwargs):
        pytest.fail("envelope legacy field reached the command/persistence boundary")

    monkeypatch.setattr(agent_limits, "execute", forbidden_persistence)
    with pytest.raises(SwarmError) as caught:
        await agent_limits.patch_agent_limits(request, auth)
    assert caught.value.code is ErrorCode.unsupported_feature
    assert all(item.code == "a20_unsupported_budget" for item in caught.value.field_errors)
