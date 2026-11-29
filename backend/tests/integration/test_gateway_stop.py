"""Шлюз как участник барьера СТОП (C15): закрывает живые вызовы, подтверждает stopped и честно называет нерассчитанное."""

import asyncio
import json
import uuid

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.gateway.models import StaticSources
from swarmdeck.gateway.relay import Gateway
from swarmdeck.gateway.stop_participant import PARTICIPANT, GatewayStopParticipant
from swarmdeck.services import paid_calls, stop
from swarmdeck.testing.gateway import (
    SSE_HEADERS,
    Upstream,
    auth_of,
    chat_body,
    paid_spec,
    snapshot,
    source_of,
    sse_delta,
)
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.c15_system import AckState, BarrierState
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

OTHERS = ("agent_runtime", "sandbox_actuator")


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
async def stack(sessionmaker):
    upstream = Upstream()
    gateway = Gateway(sessionmaker, StaticSources(source_of(paid_spec())), transport=upstream.transport())
    participant = GatewayStopParticipant(sessionmaker, gateway, interval=30)
    run = await start_run(sessionmaker, capabilities=("llm.paid",))
    yield gateway, participant, upstream, run
    await participant.aclose()
    await gateway.registry.wait_idle(5)
    await gateway.aclose()


async def configure_others(sessionmaker):
    async with transaction(sessionmaker) as session:
        for name in OTHERS:
            await stop.configure_participant(session, name, configured=True)


async def request_stop(sessionmaker):
    async with transaction(sessionmaker) as session:
        return (await stop.request_stop(session))[0]


async def acks_of(sessionmaker):
    async with transaction(sessionmaker) as session:
        barrier = (await stop.get_system_snapshot(session)).stop_barrier
    return {a.participant: a for a in barrier.acks}, barrier


async def start_call(gateway, run, *, stream=False):
    return await gateway.chat(
        auth=auth_of(run, "llm.paid"), run_token=run.run_token, raw_body=chat_body(stream=stream),
        idempotency_key=uuid.uuid4(), correlation_id="c",
    )


async def test_the_gateway_becomes_a_configured_participant_only_when_it_starts(stack, sessionmaker, owner_sessionmaker):
    _, participant, _, _ = stack

    async def configured():
        async with transaction(owner_sessionmaker) as session:
            return (await session.execute(text("SELECT configured FROM stop_participants WHERE name = 'gateway'"))).scalar_one()

    assert await configured() is False
    await participant.start()
    assert await configured() is True


async def test_an_idle_gateway_acknowledges_stopped_once_and_the_barrier_completes_with_the_others(stack, sessionmaker):
    gateway, participant, _, _ = stack
    await configure_others(sessionmaker)
    await participant.start()
    barrier = await request_stop(sessionmaker)

    acknowledged = await participant.tick()
    assert acknowledged is not None
    acks, _ = await acks_of(sessionmaker)
    assert acks[PARTICIPANT].state is AckState.stopped and acks[PARTICIPANT].pending_refs == []
    assert await participant.tick() is None  # ничего не изменилось: повторного подтверждения нет

    for name in OTHERS:
        async with transaction(sessionmaker) as session:
            await stop.acknowledge(
                session, participant=name, barrier_id=uuid.UUID(barrier.barrier_id),
                stop_epoch=int(barrier.stop_epoch), state=AckState.stopped, pending_refs=[],
            )
    _, final = await acks_of(sessionmaker)
    assert final.state is BarrierState.stopped


async def test_the_barrier_closes_a_live_stream_and_the_gateway_reports_nothing_pending(stack, sessionmaker, owner_sessionmaker):
    gateway, participant, upstream, run = stack
    await configure_others(sessionmaker)
    await participant.start()
    reached = asyncio.Event()

    async def body():
        yield sse_delta("первый")
        reached.set()
        await asyncio.sleep(3600)

    upstream.handler = lambda request: httpx.Response(200, headers=SSE_HEADERS, content=body())
    result = await start_call(gateway, run, stream=True)
    assert await anext(result.iterator) == sse_delta("первый")
    await asyncio.wait_for(reached.wait(), 10)

    await request_stop(sessionmaker)
    assert await participant.tick() is not None
    acks, _ = await acks_of(sessionmaker)
    assert acks[PARTICIPANT].state is AckState.stopped and acks[PARTICIPANT].pending_refs == []

    tail = [chunk async for chunk in result.iterator]
    assert json.loads(tail[-1].removeprefix(b"data: "))["error"]["code"] == "system_paused"
    state = await snapshot(owner_sessionmaker)
    assert [o.state for o in state["operations"]] == ["unknown"] and [r.state for r in state["reservations"]] == ["uncertain"]
    assert [e.outcome for e in state["events"]] == ["cancelled"]


async def test_a_call_that_could_not_be_settled_makes_the_ack_degraded_and_names_it(stack, sessionmaker, monkeypatch):
    gateway, participant, upstream, run = stack
    await configure_others(sessionmaker)
    await participant.start()

    async def broken(*args, **kw):
        raise SwarmError(ErrorCode.dependency_unavailable)

    monkeypatch.setattr(paid_calls, "settle_success", broken)
    with pytest.raises(SwarmError):
        await start_call(gateway, run)  # источник ответил и деньги потрачены, а расчёт не удался
    [pending] = gateway.registry.pending_refs()

    barrier = await request_stop(sessionmaker)
    await participant.tick()
    acks, current = await acks_of(sessionmaker)
    assert acks[PARTICIPANT].state is AckState.degraded and acks[PARTICIPANT].pending_refs == [str(pending)]
    for name in OTHERS:
        async with transaction(sessionmaker) as session:
            await stop.acknowledge(
                session, participant=name, barrier_id=uuid.UUID(barrier.barrier_id),
                stop_epoch=int(barrier.stop_epoch), state=AckState.stopped, pending_refs=[],
            )
    _, final = await acks_of(sessionmaker)
    assert final.state is not BarrierState.stopped  # «остановлено» нельзя сказать, пока есть нерассчитанный платный вызов


async def test_without_a_barrier_a_tick_does_nothing_and_does_not_touch_calls(stack, sessionmaker):
    gateway, participant, upstream, run = stack
    await participant.start()
    assert await participant.tick() is None
    result = await start_call(gateway, run)  # вызовы идут, как раньше
    assert result.status == 200


async def test_the_background_loop_acknowledges_on_poke_without_waiting_for_the_interval(stack, sessionmaker):
    gateway, participant, _, _ = stack
    await configure_others(sessionmaker)
    await participant.start()  # интервал 30 с: без poke подтверждения за тест не будет
    await request_stop(sessionmaker)
    participant.poke()
    for _ in range(50):
        acks, _ = await acks_of(sessionmaker)
        if PARTICIPANT in acks:
            break
        await asyncio.sleep(0.1)
    assert acks[PARTICIPANT].state is AckState.stopped


async def test_the_app_lifespan_starts_the_participant_and_the_stop_route_wakes_it(sessionmaker, owner_sessionmaker, monkeypatch):
    upstream = Upstream()
    gateway = Gateway(sessionmaker, StaticSources(source_of(paid_spec())), transport=upstream.transport())
    app = create_app(sessionmaker, FixedOwnerAuthenticator(uuid.UUID(int=9)), gateway=gateway)
    poked = []
    monkeypatch.setattr(GatewayStopParticipant, "poke", lambda self: poked.append(self))

    async with app.router.lifespan_context(app):
        assert isinstance(app.state.gateway_stop, GatewayStopParticipant)
        async with transaction(owner_sessionmaker) as session:
            configured = (await session.execute(text("SELECT configured FROM stop_participants WHERE name = 'gateway'"))).scalar_one()
        assert configured is True
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/system/stop",
                json={"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": None, "payload": {}},
            )
        assert response.status_code == 202, response.text
        assert poked == [app.state.gateway_stop]
    assert app.state.gateway_stop._task is None  # выход из приложения остановил опрос
    await gateway.aclose()


async def test_leaving_the_app_settles_calls_that_are_still_in_flight(sessionmaker, owner_sessionmaker):
    upstream = Upstream()
    arrived = asyncio.Event()

    async def hang(request):
        arrived.set()
        await asyncio.sleep(3600)

    upstream.handler = hang
    gateway = Gateway(sessionmaker, StaticSources(source_of(paid_spec())), transport=upstream.transport())
    app = create_app(sessionmaker, FixedOwnerAuthenticator(uuid.UUID(int=9)), gateway=gateway)
    run = await start_run(sessionmaker, capabilities=("llm.paid",))
    async with app.router.lifespan_context(app):
        task = asyncio.create_task(start_call(gateway, run))
        await asyncio.wait_for(arrived.wait(), 10)
    with pytest.raises(SwarmError):
        await task
    state = await snapshot(owner_sessionmaker)
    assert [o.state for o in state["operations"]] == ["unknown"] and [r.state for r in state["reservations"]] == ["uncertain"]
    assert gateway.registry.pending_refs() == []
    await gateway.aclose()


async def settle_failure_then_stop(stack, sessionmaker, monkeypatch):
    gateway, participant, _, run = stack
    await configure_others(sessionmaker)
    await participant.start()

    async def broken(*args, **kw):
        raise SwarmError(ErrorCode.dependency_unavailable)

    monkeypatch.setattr(paid_calls, "settle_success", broken)
    with pytest.raises(SwarmError):
        await start_call(gateway, run)
    [pending] = gateway.registry.pending_refs()
    return gateway, participant, pending


async def test_an_operation_the_database_has_closed_no_longer_keeps_the_ack_degraded(stack, sessionmaker, owner_sessionmaker, monkeypatch):
    gateway, participant, pending = await settle_failure_then_stop(stack, sessionmaker, monkeypatch)
    await request_stop(sessionmaker)
    await participant.tick()
    acks, _ = await acks_of(sessionmaker)
    assert acks[PARTICIPANT].state is AckState.degraded and acks[PARTICIPANT].pending_refs == [str(pending)]

    async with transaction(owner_sessionmaker) as session:  # сверка закрыла операцию в БД
        await session.execute(text("UPDATE external_operations SET state = 'succeeded' WHERE operation_id = :id"), {"id": pending})
    assert await participant.tick() is not None  # подтверждение изменилось: degraded → stopped
    acks, _ = await acks_of(sessionmaker)
    assert acks[PARTICIPANT].state is AckState.stopped and acks[PARTICIPANT].pending_refs == []
    assert gateway.registry.pending_refs() == [] and gateway.registry.unsettled() == {}


async def test_an_operation_that_is_still_open_in_the_database_stays_pending(stack, sessionmaker, owner_sessionmaker, monkeypatch):
    gateway, participant, pending = await settle_failure_then_stop(stack, sessionmaker, monkeypatch)
    await request_stop(sessionmaker)
    for state, reason in (("dispatched", None), ("unknown", "сверка ещё не закончена")):  # ни «в полёте», ни «неизвестно» забыть нельзя
        async with transaction(owner_sessionmaker) as session:
            await session.execute(
                text("UPDATE external_operations SET state = :state, unknown_reason = :reason WHERE operation_id = :id"),
                {"state": state, "reason": reason, "id": pending},
            )
        await participant.tick()
        acks, _ = await acks_of(sessionmaker)
        assert acks[PARTICIPANT].state is AckState.degraded and acks[PARTICIPANT].pending_refs == [str(pending)]
        assert gateway.registry.pending_refs() == [pending]


async def test_forgetting_a_closed_operation_never_touches_calls_that_are_still_live(stack, sessionmaker, owner_sessionmaker, monkeypatch):
    gateway, participant, pending = await settle_failure_then_stop(stack, sessionmaker, monkeypatch)
    live_operation = uuid.uuid4()
    from swarmdeck.gateway.active import ActiveCall

    call = ActiveCall(operation_id=live_operation, attempt_id=uuid.uuid4())
    gateway.registry.add(call)
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE external_operations SET state = 'failed' WHERE operation_id = :id"), {"id": pending})
    assert await participant._forget_closed(sorted([pending, live_operation])) == [live_operation]
    assert gateway.registry.unsettled() == {}


def test_unsettled_returns_a_copy_the_caller_may_mutate():
    from swarmdeck.gateway.active import ActiveCall, ActiveCalls

    registry = ActiveCalls()
    call = ActiveCall(operation_id=uuid.uuid4(), attempt_id=uuid.uuid4())
    registry.mark_unsettled(call)
    snapshot_copy = registry.unsettled()
    assert snapshot_copy == {call.attempt_id: call.operation_id}
    snapshot_copy.clear()
    assert registry.pending_refs() == [call.operation_id]
    registry.forget_unsettled(call.attempt_id)
    registry.forget_unsettled(call.attempt_id)  # повтор безвреден
    assert registry.pending_refs() == []
