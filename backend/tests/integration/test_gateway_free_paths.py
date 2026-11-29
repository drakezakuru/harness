"""Бесплатные источники — основной режим агентов: все исходы вызова обязаны завершать попытку и не вызывать платного резерва."""

import os

import httpx
import pytest
from test_gateway_db_sources import call, live_source, refused

from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.gateway.db_sources import DbSources
from swarmdeck.gateway.relay import Gateway, JsonResult
from swarmdeck.testing.gateway import Upstream, chat_body, snapshot
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import ErrorCode

pytestmark = pytest.mark.pg
FREE = {"caps": ("llm.free",), "paid": False, "free_confirmed": True}


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
def material():
    master, hmac_key = os.urandom(32), os.urandom(32)
    while master == hmac_key:
        hmac_key = os.urandom(32)
    return CryptoKeyRing({1: master}, 1), hmac_key


@pytest.fixture
async def run(sessionmaker):
    return await start_run(sessionmaker, capabilities=("llm.free",))


def gateway(sessionmaker, material, upstream, **kw):
    return Gateway(sessionmaker, DbSources(sessionmaker), transport=upstream.transport(), keys=material[0], **kw)


async def test_a_free_upstream_error_finalizes_the_attempt_with_zero_cost(sessionmaker, material, run):
    await live_source(sessionmaker, material, **FREE)
    gw = gateway(sessionmaker, material, Upstream(handler=lambda r: httpx.Response(500, json={"error": "x"})), max_attempts=1)
    await refused(gw, run, ErrorCode.dependency_unavailable, caps=("llm.free",))
    await gw.registry.wait_idle(5)
    snap = await snapshot(sessionmaker)
    (attempt,) = snap["attempts"]
    (event,) = snap["events"]
    assert attempt.state == "final" and attempt.sent == "yes"
    assert event.outcome == "error" and event.paid is False and event.cost_usd == 0
    assert all(r.state != "held" for r in snap["reservations"])  # бесплатный вызов денег не держит


async def test_a_free_transport_failure_is_unknown_and_does_not_hold_money(sessionmaker, material, run):
    await live_source(sessionmaker, material, **FREE)

    def boom(request):
        raise httpx.ConnectError("нет связи")

    gw = gateway(sessionmaker, material, Upstream(handler=boom))
    await refused(gw, run, ErrorCode.dependency_unavailable, caps=("llm.free",))
    await gw.registry.wait_idle(5)
    snap = await snapshot(sessionmaker)
    (event,) = snap["events"]
    assert event.outcome == "unknown" and event.paid is False
    assert all(r.state not in ("held", "dispatched") or r.upper_bound_usd in (None, 0) for r in snap["reservations"])


async def test_a_free_success_after_a_free_failure_leaves_one_operation_with_two_final_attempts(sessionmaker, material, run):
    made = [await live_source(sessionmaker, material, prices=("0", "0"), **FREE) for _ in range(2)]
    made.sort(key=lambda item: item[0].source_id)  # цена у бесплатных нулевая: порядок выбора — по id источника
    (first, _, key_a), (second, _, key_b) = made

    def handler(request):
        key = request.headers["authorization"].removeprefix("Bearer ")
        return httpx.Response(503) if key == key_a else httpx.Response(200, json={"id": "x", "object": "chat.completion", "model": "vendor/m", "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}})

    gw = gateway(sessionmaker, material, Upstream(handler=handler))
    assert isinstance(await call(gw, run, chat_body("m"), caps=("llm.free",)), JsonResult)
    await gw.registry.wait_idle(5)
    snap = await snapshot(sessionmaker)
    assert len(snap["operations"]) == 1 and snap["operations"][0].state == "succeeded"
    assert [a.state for a in snap["attempts"]] == ["final", "final"]
