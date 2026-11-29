"""Шлюз: переход к следующему бесплатному источнику при беде источника — в той же операции, ограниченно и без платных повторов."""

import os

import httpx
import pytest
from test_gateway_breaker import state_of
from test_gateway_db_sources import (
    call,
    live_source,
    refused,
)

from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.gateway.db_sources import DbSources
from swarmdeck.gateway.relay import Gateway, JsonResult
from swarmdeck.testing.gateway import Upstream, completion, snapshot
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
    return await start_run(sessionmaker, capabilities=("llm.paid", "llm.free"))


def by_key(plan):
    """Источник различается ключом: `plan` — {секрет: статус или None для успеха}; журнал — по порядку обращений."""
    hits: list[str] = []

    def handler(request):
        key = request.headers["authorization"].removeprefix("Bearer ")
        hits.append(key)
        status = plan[key]
        if status is None:
            return httpx.Response(200, json=completion())
        return httpx.Response(status, json={"error": "x"}, headers={"Retry-After": "30"} if status == 429 else {})

    return Upstream(handler=handler), hits


async def three_free(sessionmaker, material):
    """Три бесплатных источника одной модели; цена у бесплатного нулевая, поэтому при равенстве порядок выбора — по id источника."""
    made = [await live_source(sessionmaker, material, prices=("0", "0"), **FREE) for _ in range(3)]
    made.sort(key=lambda item: item[0].source_id)
    return [source for source, _, _ in made], [secret for _, _, secret in made]


def gateway(sessionmaker, material, upstream, **kw):
    return Gateway(sessionmaker, DbSources(sessionmaker), transport=upstream.transport(), keys=material[0], **kw)


async def test_a_failing_free_source_falls_through_to_the_next_one_inside_one_operation(sessionmaker, owner_sessionmaker, material, run):
    sources, keys = await three_free(sessionmaker, material)
    upstream, hits = by_key({keys[0]: 503, keys[1]: None, keys[2]: None})
    gw = gateway(sessionmaker, material, upstream)
    result = await call(gw, run, caps=("llm.free",))
    await gw.registry.wait_idle(5)
    assert isinstance(result, JsonResult) and hits == [keys[0], keys[1]]
    snap = await snapshot(sessionmaker)
    assert len(snap["operations"]) == 1 and [a.attempt_no for a in snap["attempts"]] == [1, 2]
    assert [e.outcome for e in snap["events"]] == ["error", "success"]  # первая попытка учтена как ошибка, вторая — как успех


async def test_a_429_cools_the_first_source_down_and_the_call_still_succeeds(sessionmaker, owner_sessionmaker, material, run):
    sources, keys = await three_free(sessionmaker, material)
    upstream, hits = by_key({keys[0]: 429, keys[1]: None, keys[2]: None})
    gw = gateway(sessionmaker, material, upstream)
    assert isinstance(await call(gw, run, caps=("llm.free",)), JsonResult)
    await gw.registry.wait_idle(5)
    assert (await state_of(owner_sessionmaker, sources[0]))[0] == "open"
    assert hits == [keys[0], keys[1]]
    assert isinstance(await call(gw, run, caps=("llm.free",)), JsonResult)  # следующий вызов первый источник уже не трогает
    assert hits[2:] == [keys[1]]


async def test_a_request_error_is_not_retried_elsewhere(sessionmaker, material, run):
    sources, keys = await three_free(sessionmaker, material)
    upstream, hits = by_key({keys[0]: 422, keys[1]: None, keys[2]: None})
    gw = gateway(sessionmaker, material, upstream)
    await refused(gw, run, ErrorCode.validation_error, caps=("llm.free",))
    assert hits == [keys[0]]


async def test_paid_calls_never_fall_through(sessionmaker, material, run):
    made = [await live_source(sessionmaker, material, prices=("1", str(price))) for price in (1, 2)]
    keys = [secret for _, _, secret in made]
    upstream, hits = by_key({keys[0]: 503, keys[1]: None})
    gw = gateway(sessionmaker, material, upstream)
    await refused(gw, run, ErrorCode.dependency_unavailable)
    assert hits == [keys[0]]  # платная попытка — ровно одна: второй источник не вызван


async def test_attempts_are_bounded_and_the_last_upstream_error_is_returned(sessionmaker, material, run):
    sources, keys = await three_free(sessionmaker, material)
    upstream, hits = by_key({keys[0]: 503, keys[1]: 502, keys[2]: 500})
    gw = gateway(sessionmaker, material, upstream, max_attempts=2)
    await refused(gw, run, ErrorCode.dependency_unavailable, caps=("llm.free",))
    assert hits == [keys[0], keys[1]]  # третий не тронут: предел попыток

    upstream, hits = by_key({keys[0]: 503, keys[1]: 502, keys[2]: 500})
    await refused(gateway(sessionmaker, material, upstream), run, ErrorCode.dependency_unavailable, caps=("llm.free",))
    assert hits == keys  # по умолчанию три попытки подряд; итог — ошибка последнего источника, а не «модель не найдена»


async def test_a_failing_free_source_never_hands_the_call_to_a_paid_one(sessionmaker, material, run):
    free, _, free_key = await live_source(sessionmaker, material, prices=("0", "0"), **FREE)
    paid, _, paid_key = await live_source(sessionmaker, material, prices=("1", "1"))  # платный источник той же модели
    upstream, hits = by_key({free_key: 503, paid_key: None})
    gw = gateway(sessionmaker, material, upstream)
    await refused(gw, run, ErrorCode.dependency_unavailable)  # у запуска есть и llm.paid
    assert hits == [free_key]  # платный источник не вызван: переход только между бесплатными
