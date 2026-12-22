"""Agent gateway requests carry no token budget; null content and bounded retries are unchanged."""

import json
from types import SimpleNamespace

import pytest

from swarmdeck.agents.service_port import gateway_chat
from swarmdeck.wire.errors import ErrorCode, SwarmError


class FakeGateway:
    def __init__(self, content):
        self.content, self.sent = content, []

    async def chat(self, *, auth, run_token, raw_body, idempotency_key, correlation_id):
        self.sent.append(json.loads(raw_body))
        body = {"choices": [{"message": {"role": "assistant", "content": self.content}, "finish_reason": "length"}]}
        return SimpleNamespace(body=json.dumps(body).encode())


async def call(content, **kw):
    gateway = FakeGateway(content)
    chat = gateway_chat(gateway, auth=None, run_token="t", model="m", **kw)
    return await chat([{"role": "user", "content": "x"}]), gateway


async def test_a_normal_reply_is_returned_without_a_token_limit():
    text, gateway = await call('{"action":"finish"}')
    assert text == '{"action":"finish"}'
    assert "max_tokens" not in gateway.sent[0] and "max_completion_tokens" not in gateway.sent[0]


def test_the_removed_token_limit_cannot_be_forwarded():
    with pytest.raises(TypeError):
        gateway_chat(None, auth=None, run_token="t", model="m", max_tokens=4096)


async def test_a_null_content_becomes_an_empty_reply_for_the_loop_to_treat_as_a_format_error():
    text, _ = await call(None)
    assert text == ""


async def test_a_non_text_content_is_a_provider_failure():
    with pytest.raises(SwarmError) as info:
        await call([{"type": "text"}])
    assert info.value.code is ErrorCode.dependency_unavailable


class FlakyGateway(FakeGateway):
    def __init__(self, failures, error=ErrorCode.dependency_unavailable):
        super().__init__("ok")
        self.failures, self.error = failures, error

    async def chat(self, **kw):
        if self.failures > 0:
            self.failures -= 1
            raise SwarmError(self.error)
        return await super().chat(**kw)


async def test_a_temporary_source_failure_is_retried_with_backoff_instead_of_killing_the_run():
    pauses = []

    async def sleep(seconds):
        pauses.append(seconds)

    gateway = FlakyGateway(2)
    chat = gateway_chat(gateway, auth=None, run_token="t", model="m", sleep=sleep)
    assert await chat([{"role": "user", "content": "x"}]) == "ok"
    assert pauses == [5.0, 10.0]


async def test_retries_are_bounded_and_other_errors_are_not_retried():
    async def sleep(seconds):
        pass

    with pytest.raises(SwarmError):
        await gateway_chat(FlakyGateway(99), auth=None, run_token="t", model="m", sleep=sleep)([{"role": "user", "content": "x"}])
    gateway = FlakyGateway(1, error=ErrorCode.forbidden)
    with pytest.raises(SwarmError):
        await gateway_chat(gateway, auth=None, run_token="t", model="m", sleep=sleep)([{"role": "user", "content": "x"}])
    assert gateway.failures == 0  # одна попытка и сразу отказ


async def test_a_paid_capable_run_is_never_retried_after_an_unclear_failure():
    from types import SimpleNamespace

    async def sleep(seconds):
        raise AssertionError("платный запуск не должен ждать и повторять")

    gateway = FlakyGateway(1)
    chat = gateway_chat(gateway, auth=SimpleNamespace(capability_refs=("llm.free", "llm.paid")), run_token="t", model="m", sleep=sleep)
    with pytest.raises(SwarmError):
        await chat([{"role": "user", "content": "x"}])
    assert gateway.failures == 0
