"""L10-SMALL-MODEL адресный ремонт: неполный исход модели и автоматический fresh-replay.

Точный мост держит sha256 тела после unknown-исхода и отвечает 409 `client_unknown_hold`
на повтор ТОГО ЖЕ тела. Повтор сохранённого body не даёт ответа модели — шлюз агента обязан
отправить новый запрос с уникальной меткой и повторить неполный исход автоматически.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from swarmdeck.agents.service_port import gateway_chat
from swarmdeck.gateway.chat import with_request_nonce
from swarmdeck.wire.errors import ErrorCode, SwarmError


def completion(text: str) -> SimpleNamespace:
    body = {"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}
    return SimpleNamespace(body=json.dumps(body).encode())


def test_nonce_marks_the_last_user_message_without_losing_its_text():
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "question"},
        {"role": "assistant", "content": "answer"},
        {"role": "user", "content": "last"},
    ]
    marked = with_request_nonce(messages, "abc123")
    assert [m["content"] for m in marked[:3]] == ["system", "question", "answer"] == [m["content"] for m in messages[:3]]
    assert marked[-1]["content"] == "last [req:abc123]"
    assert messages[-1]["content"] == "last"  # исходные сообщения не мутируются


def test_nonce_works_without_a_user_message_and_rejects_injection():
    assert with_request_nonce([{"role": "assistant", "content": "x"}], "n1")[-1] == {"role": "user", "content": "[req:n1]"}
    for bad in ("", "a\nb", "a\rb"):
        with pytest.raises(ValueError):
            with_request_nonce([{"role": "user", "content": "x"}], bad)


class HoldingGateway:
    """Имитация ledger точного моста: 409 на повтор уже отправленного тела, ответ — на новое."""

    def __init__(self, *, fail_first: bool = False, code: ErrorCode = ErrorCode.dependency_unavailable):
        self.seen: list[dict] = []
        self.fail_first = fail_first
        self.code = code

    async def chat(self, *, auth, run_token, raw_body, idempotency_key, correlation_id):
        parsed = json.loads(raw_body)
        self.seen.append(parsed)
        if self.fail_first and len(self.seen) == 1:
            raise SwarmError(self.code, "Источник модели недоступен.")
        if parsed in self.seen[:-1]:
            raise SwarmError(ErrorCode.dependency_unavailable, "client_unknown_hold")
        return completion("ok")


async def test_two_calls_are_two_different_requests_not_a_replay_of_one_body():
    gateway = HoldingGateway()
    chat = gateway_chat(gateway, auth=None, run_token="t", model="m")
    assert await chat([{"role": "user", "content": "same question"}]) == "ok"
    assert await chat([{"role": "user", "content": "same question"}]) == "ok"
    assert len(gateway.seen) == 2
    assert gateway.seen[0] != gateway.seen[1]  # уникальный nonce в каждом запросе


async def test_non_complete_outcome_is_automatically_replayed_with_a_fresh_body():
    pauses: list[float] = []

    async def sleep(seconds):
        pauses.append(seconds)

    gateway = HoldingGateway(fail_first=True)
    chat = gateway_chat(gateway, auth=None, run_token="t", model="m", sleep=sleep)
    assert await chat([{"role": "user", "content": "question"}]) == "ok"
    assert len(gateway.seen) == 2
    assert gateway.seen[0] != gateway.seen[1]
    assert pauses == [5.0]


async def test_operation_unknown_is_replayed_for_a_free_run():
    pauses: list[float] = []

    async def sleep(seconds):
        pauses.append(seconds)

    gateway = HoldingGateway(fail_first=True, code=ErrorCode.operation_unknown)
    chat = gateway_chat(gateway, auth=None, run_token="t", model="m", sleep=sleep)
    assert await chat([{"role": "user", "content": "question"}]) == "ok"
    assert len(gateway.seen) == 2


async def test_paid_run_is_never_replayed_after_a_non_complete_outcome():
    async def sleep(seconds):
        raise AssertionError("платный запуск не должен повторять неполный исход")

    gateway = HoldingGateway(fail_first=True)
    chat = gateway_chat(
        gateway, auth=SimpleNamespace(capability_refs=("llm.free", "llm.paid")), run_token="t", model="m", sleep=sleep
    )
    with pytest.raises(SwarmError):
        await chat([{"role": "user", "content": "question"}])
    assert len(gateway.seen) == 1
