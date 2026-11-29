"""L8-QUOTA-CLASS: ServicePort не ретраит исчерпанную квоту до reset; короткий лимит частоты — по-прежнему с ожиданием."""

import uuid

import pytest

from swarmdeck.agents.service_port import ServicePort
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

RUN, TASK = uuid.UUID(int=1), uuid.UUID(int=2)


def port(chat_fn):
    return ServicePort(
        None, task_id=TASK, run_id=RUN, run_token="tok", owner_id=uuid.UUID(int=3), capabilities=(),
        chat_fn=chat_fn, storage=None, producer_id=uuid.UUID(int=4),
    )


def quota_error(retry_after_ms):
    return SwarmError(
        ErrorCode.rate_limited, retry_after_ms=retry_after_ms,
        field_errors=[FieldError(field="$", code="quota_exhausted")],
    )


@pytest.mark.parametrize("reset_ms", [None, 1_000, 3_600_000, 86_400_000])
async def test_quota_is_not_retried_before_reset(reset_ms):
    calls, sleeps = [], []

    async def chat_fn(messages):
        calls.append(1)
        raise quota_error(reset_ms)

    p = port(chat_fn)

    async def sleep(seconds):
        sleeps.append(seconds)

    p._sleep = sleep
    with pytest.raises(SwarmError) as info:
        await p.chat([{"role": "user", "content": "привет"}])
    assert info.value.code is ErrorCode.rate_limited
    assert any(fe.code == "quota_exhausted" for fe in info.value.field_errors)
    assert len(calls) == 1 and sleeps == []  # ни одного слепого повтора до reset_at


async def test_quota_with_a_short_reset_is_still_not_retried_locally():
    # даже короткий reset ждёт шлюз/оркестратор (breaker до reset_at), а не цикл повторов порта
    calls = []

    async def chat_fn(messages):
        calls.append(1)
        if len(calls) == 1:
            raise quota_error(500)
        return "ответ"

    with pytest.raises(SwarmError):
        await port(chat_fn).chat([])
    assert len(calls) == 1


async def test_plain_rate_limit_keeps_the_capped_retry_behaviour():
    calls, sleeps = [], []

    async def chat_fn(messages):
        calls.append(1)
        if len(calls) <= 2:
            raise SwarmError(ErrorCode.rate_limited, retry_after_ms=1_000)
        return "наконец"

    p = port(chat_fn)

    async def sleep(seconds):
        sleeps.append(seconds)

    async def heartbeat():
        pass

    p._sleep, p.heartbeat = sleep, heartbeat
    assert await p.chat([]) == "наконец"
    assert len(calls) == 3 and sleeps == [1.0, 1.0]


async def test_auth_invalid_is_not_retried():
    calls = []

    async def chat_fn(messages):
        calls.append(1)
        raise SwarmError(
            ErrorCode.dependency_unavailable,
            field_errors=[FieldError(field="$", code="auth_invalid")],
        )

    with pytest.raises(SwarmError):
        await port(chat_fn).chat([])
    assert len(calls) == 1
