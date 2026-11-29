"""Потоки (SSE) шлюза на настоящем PostgreSQL (→ B32, B33): успех — только дочитав до [DONE]; закрытие клиентом,
СТОП, обрыв источника и молчащий читатель дают unknown с удержанием полной границы; учёт не зависит от читателя."""

import asyncio
import json
import uuid
from decimal import Decimal

import httpx
import pytest

from swarmdeck.core.db import transaction
from swarmdeck.gateway.models import StaticSources
from swarmdeck.gateway.relay import Gateway, JsonResult, StreamResult
from swarmdeck.services import budget
from swarmdeck.testing.gateway import (
    DONE,
    SSE_HEADERS,
    RawSseServer,
    Upstream,
    auth_of,
    chat_body,
    completion,
    paid_spec,
    snapshot,
    source_of,
    sse_delta,
    sse_usage,
)
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import utc_now

pytestmark = pytest.mark.pg

COST = Decimal("0.0004")  # 100 токенов входа и 20 выхода по тарифу 2 / 10 долларов за миллион
FULL = [sse_delta("при"), sse_delta("вет"), sse_usage(100, 20), DONE]


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
async def make_gateway(sessionmaker):
    gateways: list[Gateway] = []

    def factory(upstream: Upstream | None, *specs, base_url=None, **kw) -> Gateway:
        extra = {"base_url": base_url} if base_url else {}
        transport = upstream.transport() if upstream is not None else None
        if upstream is None:
            kw.setdefault("pin_endpoints", False)  # стенд на настоящем сокете loopback — границу сети он бы отклонил
        gateway = Gateway(sessionmaker, StaticSources(source_of(*specs, **extra)), transport=transport, **kw)
        gateways.append(gateway)
        return gateway

    yield factory
    for gateway in gateways:
        await gateway.registry.wait_idle(5)
        await gateway.aclose()


@pytest.fixture
async def run(sessionmaker):
    return await start_run(sessionmaker, capabilities=("llm.paid",))


def sse_response(chunks, *, then_hang=False, then_fail=None, status=200, headers=None, reached=None):
    """Ответ-поток: заданные куски, затем (по сценарию) тишина или обрыв. `reached` — шлюз уже ждёт следующий кусок."""

    async def body():
        for chunk in chunks:
            yield chunk
        if then_hang:
            if reached is not None:
                reached.set()
            await asyncio.sleep(3600)
        if then_fail is not None:
            raise then_fail

    return httpx.Response(status, headers=headers or SSE_HEADERS, content=body())


async def start(gateway, run, **extra):
    return await gateway.chat(
        auth=auth_of(run, "llm.paid"), run_token=run.run_token, raw_body=chat_body(stream=True, **extra),
        idempotency_key=uuid.uuid4(), correlation_id="corr-stream",
    )


async def refused(gateway, run, code: ErrorCode) -> SwarmError:
    with pytest.raises(SwarmError) as caught:
        await start(gateway, run)
    assert caught.value.code is code, caught.value
    return caught.value


async def drain(result) -> list[bytes]:
    return [chunk async for chunk in result.iterator]


def split_error(chunks) -> tuple[list[bytes], dict]:
    """Оборванный поток заканчивается событием ошибки (без [DONE]); возвращает данные до него и саму ошибку."""
    assert chunks and chunks[-1].startswith(b'data: {"error"'), chunks
    assert DONE not in chunks
    return chunks[:-1], json.loads(chunks[-1][len(b"data: ") :])["error"]


async def drain_until_error(result) -> tuple[list[bytes], dict]:
    return split_error(await drain(result))


def only(rows):
    assert len(rows) == 1, rows
    return rows[0]


async def exposure(sessionmaker):
    async with transaction(sessionmaker) as session:
        return await budget.get_budget_exposure(session, "paid_global", at=utc_now())


async def final_state(owner_sessionmaker):
    state = await snapshot(owner_sessionmaker)
    return tuple(only(state[k]) for k in ("operations", "attempts", "reservations", "events"))


async def test_a_stream_read_to_done_is_relayed_unchanged_and_settled_by_the_reported_usage(
    make_gateway, run, sessionmaker, owner_sessionmaker
):
    upstream = Upstream(lambda request: sse_response(FULL))
    gateway = make_gateway(upstream, paid_spec())
    result = await start(gateway, run)

    assert isinstance(result, StreamResult)
    assert result.headers["Content-Type"] == "text/event-stream" and result.headers["Cache-Control"] == "no-store"
    assert "X-Swarm-Operation-Id" in result.headers
    assert b"".join(await drain(result)) == b"".join(FULL)
    assert upstream.last_json()["stream"] is True and upstream.last_json()["stream_options"] == {"include_usage": True}
    await gateway.registry.wait_idle(5)

    operation, attempt, reservation, event = await final_state(owner_sessionmaker)
    assert (operation.state, attempt.outcome, attempt.sent) == ("succeeded", "success", "yes")
    assert (reservation.state, reservation.actual_cost_usd) == ("settled", COST)
    assert (event.cost_usd, event.cost_basis, event.tokens_in, event.tokens_out) == (COST, "tariff_calculated", 100, 20)
    assert event.meta["reported_model"] == "up-paid-m"
    assert (await exposure(sessionmaker)).known_cost_usd == COST
    assert gateway.registry.pending_refs() == []


async def test_done_ends_the_answer_even_if_the_source_keeps_the_connection_open(make_gateway, run, owner_sessionmaker):
    reached = asyncio.Event()
    upstream = Upstream(lambda request: sse_response(FULL, then_hang=True, reached=reached))
    gateway = make_gateway(upstream, paid_spec())
    result = await start(gateway, run)
    chunks = await asyncio.wait_for(drain(result), 5)  # раньше насос ждал конца соединения до тайм-аута чтения источника
    assert b"".join(chunks) == b"".join(FULL)
    await gateway.registry.wait_idle(5)
    operation, _, reservation, _ = await final_state(owner_sessionmaker)
    assert (operation.state, reservation.state) == ("succeeded", "settled")


async def test_a_stream_that_ends_without_done_is_unknown_and_the_reader_gets_an_error_not_a_quiet_end(
    make_gateway, run, sessionmaker, owner_sessionmaker
):
    upstream = Upstream(lambda request: sse_response(FULL[:3]))  # usage есть, [DONE] нет
    gateway = make_gateway(upstream, paid_spec())
    got, error = await drain_until_error(await start(gateway, run))

    assert b"".join(got) == b"".join(FULL[:3]) and error["code"] == "dependency_unavailable" and error["operation_id"]
    assert error["type"] == "swarmdeck_error" and "models.invalid" not in str(error)
    await gateway.registry.wait_idle(5)
    operation, attempt, reservation, event = await final_state(owner_sessionmaker)
    assert (operation.state, attempt.sent, reservation.state) == ("unknown", "unknown", "uncertain")
    assert (event.outcome, event.cost_usd, event.cost_basis) == ("unknown", None, "unknown")
    assert (await exposure(sessionmaker)).unsettled_bounds_usd == reservation.upper_bound_usd


@pytest.mark.parametrize(
    "failure", [httpx.ReadError("сброс"), httpx.RemoteProtocolError("обрыв"), httpx.ReadTimeout("тишина")]
)
async def test_a_source_failure_in_the_middle_of_a_stream_is_unknown(make_gateway, run, owner_sessionmaker, failure):
    upstream = Upstream(lambda request: sse_response(FULL[:1], then_fail=failure))
    gateway = make_gateway(upstream, paid_spec())
    got, error = await drain_until_error(await start(gateway, run))
    assert got == FULL[:1] and error["code"] == "dependency_unavailable"
    await gateway.registry.wait_idle(5)
    operation, _, reservation, event = await final_state(owner_sessionmaker)
    assert (operation.state, reservation.state, event.outcome) == ("unknown", "uncertain", "unknown")


async def test_a_reader_that_goes_away_leaves_an_unknown_cancelled_call_with_the_full_bound(
    make_gateway, run, sessionmaker, owner_sessionmaker
):
    reached = asyncio.Event()
    upstream = Upstream(lambda request: sse_response(FULL[:1], then_hang=True, reached=reached))
    gateway = make_gateway(upstream, paid_spec())
    result = await start(gateway, run)
    iterator = result.iterator
    assert await anext(iterator) == FULL[0]
    await asyncio.wait_for(reached.wait(), 10)
    await iterator.aclose()  # клиент закрыл соединение, пока источник молчит
    await gateway.registry.wait_idle(5)

    operation, _, reservation, event = await final_state(owner_sessionmaker)
    assert (operation.state, reservation.state, event.outcome, event.cost_usd) == ("unknown", "uncertain", "cancelled", None)
    assert (await exposure(sessionmaker)).unsettled_bounds_usd == reservation.upper_bound_usd > 0
    assert gateway.registry.pending_refs() == []


async def test_a_result_that_was_never_iterated_is_still_settled_when_it_is_closed(make_gateway, run, owner_sessionmaker):
    reached = asyncio.Event()
    gateway = make_gateway(Upstream(lambda request: sse_response(FULL[:1], then_hang=True, reached=reached)), paid_spec())
    result = await start(gateway, run)
    await asyncio.wait_for(reached.wait(), 10)
    await result.aclose()  # генератор не запускался: его собственный finally не выполнится
    await gateway.registry.wait_idle(5)
    operation, _, reservation, event = await final_state(owner_sessionmaker)
    assert (operation.state, reservation.state, event.outcome) == ("unknown", "uncertain", "cancelled")


async def test_a_reader_that_never_reads_is_cut_off_after_the_stall_timeout(make_gateway, run, owner_sessionmaker):
    many = [sse_delta(str(i)) for i in range(50)]
    gateway = make_gateway(
        Upstream(lambda request: sse_response(many, then_hang=True)), paid_spec(), stall_timeout=0.3, stream_queue_chunks=2
    )
    await start(gateway, run)  # результат брошен: ни чтения, ни закрытия
    await gateway.registry.wait_idle(10)
    operation, _, reservation, event = await final_state(owner_sessionmaker)
    assert (operation.state, reservation.state, event.outcome) == ("unknown", "uncertain", "cancelled")
    assert gateway.registry.pending_refs() == []


async def test_a_slow_reader_gets_every_chunk_in_order_without_unbounded_buffering(make_gateway, run, owner_sessionmaker):
    chunks = [sse_delta(str(i)) for i in range(40)] + [sse_usage(100, 20), DONE]
    gateway = make_gateway(Upstream(lambda request: sse_response(chunks)), paid_spec(), stream_queue_chunks=2)
    result = await start(gateway, run)
    got = []
    async for chunk in result.iterator:
        got.append(chunk)
        await asyncio.sleep(0.002)
    assert got == chunks
    await gateway.registry.wait_idle(5)
    operation, _, reservation, _ = await final_state(owner_sessionmaker)
    assert (operation.state, reservation.state) == ("succeeded", "settled")


async def test_accounting_does_not_wait_for_a_reader_when_the_source_already_finished(
    make_gateway, run, owner_sessionmaker
):
    gateway = make_gateway(Upstream(lambda request: sse_response(FULL)), paid_spec())
    result = await start(gateway, run)
    assert await anext(result.iterator) == FULL[0]
    await gateway.registry.wait_idle(5)  # источник дочитан до [DONE], читатель ещё держит остаток
    operation, _, reservation, event = await final_state(owner_sessionmaker)
    assert (operation.state, reservation.state, event.cost_usd) == ("succeeded", "settled", COST)
    assert b"".join([FULL[0], *await drain(result)]) == b"".join(FULL)


async def test_stop_closes_a_stream_waiting_for_the_next_chunk_and_reports_nothing_pending(
    make_gateway, run, owner_sessionmaker
):
    reached = asyncio.Event()
    gateway = make_gateway(Upstream(lambda request: sse_response(FULL[:1], then_hang=True, reached=reached)), paid_spec())
    result = await start(gateway, run)
    assert await anext(result.iterator) == FULL[0]
    await asyncio.wait_for(reached.wait(), 10)  # насос уже ждёт следующий кусок

    assert await gateway.stop_calls() == []
    _, error = split_error([chunk async for chunk in result.iterator])
    assert error["code"] == "system_paused" and error["operation_id"]
    operation, _, reservation, event = await final_state(owner_sessionmaker)
    assert (operation.state, reservation.state, event.outcome) == ("unknown", "uncertain", "cancelled")


async def test_stop_before_the_first_byte_refuses_the_call_and_keeps_the_bound(make_gateway, run, owner_sessionmaker):
    arrived = asyncio.Event()

    async def silent(request):
        async def never():
            arrived.set()  # шлюз ждёт первый байт
            await asyncio.sleep(3600)
            yield b""

        return httpx.Response(200, headers=SSE_HEADERS, content=never())

    gateway = make_gateway(Upstream(silent), paid_spec())
    task = asyncio.create_task(start(gateway, run))
    await asyncio.wait_for(arrived.wait(), 10)
    assert await gateway.stop_calls() == []
    with pytest.raises(SwarmError) as caught:
        await task
    assert caught.value.code is ErrorCode.system_paused
    operation, _, reservation, event = await final_state(owner_sessionmaker)
    assert (operation.state, reservation.state, event.outcome) == ("unknown", "uncertain", "cancelled")


async def test_an_empty_or_non_stream_answer_to_a_stream_request_is_unknown(make_gateway, run, owner_sessionmaker):
    empty = make_gateway(Upstream(lambda request: sse_response([])), paid_spec())
    await refused(empty, run, ErrorCode.dependency_unavailable)
    json_instead = make_gateway(Upstream(lambda request: httpx.Response(200, json=completion(1, 1))), paid_spec())
    await refused(json_instead, run, ErrorCode.dependency_unavailable)
    state = await snapshot(owner_sessionmaker)
    assert [o.state for o in state["operations"]] == ["unknown", "unknown"]
    assert [r.state for r in state["reservations"]] == ["uncertain", "uncertain"]


async def test_a_source_error_before_the_stream_starts_is_a_known_error(make_gateway, run, owner_sessionmaker):
    upstream = Upstream(lambda request: httpx.Response(429, headers={"retry-after": "3"}, json={"error": "slow down"}))
    error = await refused(make_gateway(upstream, paid_spec()), run, ErrorCode.rate_limited)
    assert error.retry_after_ms == 3000
    operation, attempt, reservation, _ = await final_state(owner_sessionmaker)
    assert (operation.state, attempt.sent, reservation.state) == ("failed", "yes", "uncertain")


async def test_a_stream_over_the_limit_is_cut_and_unknown(make_gateway, run, owner_sessionmaker):
    chunks = [sse_delta("x" * 100) for _ in range(30)]
    gateway = make_gateway(Upstream(lambda request: sse_response(chunks)), paid_spec(), max_response_bytes=100)
    got, error = await drain_until_error(await start(gateway, run))
    assert error["code"] == "dependency_unavailable" and sum(map(len, got)) <= 100 * 8 + 200
    await gateway.registry.wait_idle(5)
    operation, _, reservation, _ = await final_state(owner_sessionmaker)
    assert (operation.state, reservation.state) == ("unknown", "uncertain")


async def test_closing_the_stream_really_drops_the_connection_to_the_source(make_gateway, run, owner_sessionmaker):
    async with RawSseServer() as server:
        gateway = make_gateway(None, paid_spec(), base_url=server.base_url)
        result = await start(gateway, run)
        assert await anext(result.iterator) == server.first
        assert server.requests == 1 and not server.disconnected.is_set()
        await asyncio.sleep(0.1)
        await result.iterator.aclose()
        await asyncio.wait_for(server.disconnected.wait(), 10)  # источник перестал генерировать (и списывать)
        await gateway.registry.wait_idle(5)
    operation, _, reservation, event = await final_state(owner_sessionmaker)
    assert (operation.state, reservation.state, event.outcome) == ("unknown", "uncertain", "cancelled")


async def test_stop_drops_the_connection_to_the_source_too(make_gateway, run, owner_sessionmaker):
    async with RawSseServer() as server:
        gateway = make_gateway(None, paid_spec(), base_url=server.base_url)
        result = await start(gateway, run)
        assert await anext(result.iterator) == server.first
        await asyncio.sleep(0.1)  # насос уже ждёт следующий кусок на сокете
        assert await gateway.stop_calls() == []
        await asyncio.wait_for(server.disconnected.wait(), 10)
        _, error = split_error([chunk async for chunk in result.iterator])
        assert error["code"] == "system_paused"


async def test_non_stream_json_still_works_beside_streams(make_gateway, run):
    gateway = make_gateway(Upstream(), paid_spec())
    result = await gateway.chat(
        auth=auth_of(run, "llm.paid"), run_token=run.run_token, raw_body=chat_body(),
        idempotency_key=uuid.uuid4(), correlation_id="c",
    )
    assert isinstance(result, JsonResult)
