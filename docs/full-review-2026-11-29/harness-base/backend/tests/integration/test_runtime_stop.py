"""Рабочий цикл как участник СТОП (`agent_runtime`): без него барьер не мог стать `stopped`, и снять СТОП было нельзя."""

import asyncio
import uuid

import pytest
from sqlalchemy import text
from test_worker import Models, build, j, make_task, prepare, settle

from swarmdeck.core.db import transaction
from swarmdeck.runtime.stop_participant import PARTICIPANT
from swarmdeck.services import recovery, resources, stop
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.c15_system import AckState, BarrierState
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
OTHERS = ("gateway", "sandbox_actuator")


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def configure_others(sessionmaker):
    async with transaction(sessionmaker) as session:
        for name in OTHERS:
            await stop.configure_participant(session, name, configured=True)


async def request_stop(sessionmaker):
    async with transaction(sessionmaker) as session:
        return (await stop.request_stop(session))[0]


async def barrier_of(sessionmaker):
    async with transaction(sessionmaker) as session:
        return (await stop.get_system_snapshot(session)).stop_barrier


async def ack_others(sessionmaker, barrier):
    for name in OTHERS:
        async with transaction(sessionmaker) as session:
            await stop.acknowledge(
                session, participant=name, barrier_id=uuid.UUID(barrier.barrier_id), stop_epoch=int(barrier.stop_epoch),
                state=AckState.stopped, pending_refs=[],
            )


async def lead(worker):
    await worker.tick()  # первый проход берёт лидерство
    assert worker._leadership is not None


async def test_an_idle_runtime_acknowledges_stopped_and_the_barrier_can_complete(sessionmaker, tmp_path):
    await prepare(sessionmaker)
    worker, _ = build(sessionmaker, tmp_path, Models())
    await lead(worker)
    await configure_others(sessionmaker)
    await worker.stop_participant.start()
    barrier = await request_stop(sessionmaker)
    try:
        assert await worker.stop_participant.tick() is not None
        assert await worker.stop_participant.tick() is None  # без изменений — повторного подтверждения нет
        await ack_others(sessionmaker, barrier)
        final = await barrier_of(sessionmaker)
        acks = {a.participant: a for a in final.acks}
        assert acks[PARTICIPANT].state is AckState.stopped and final.state is BarrierState.stopped
    finally:
        await worker.stop_participant.aclose()


async def test_a_live_agent_loop_is_named_in_a_degraded_ack_and_cancelled_after_the_grace_period(sessionmaker, tmp_path):
    await prepare(sessionmaker)
    models = Models()
    models.scripts["долго"] = [j(action="finish", outcome="completed", summary="не дойдёт")]
    models.gates["долго"] = asyncio.Event()  # модель «думает», пока не отпустят
    worker, actuator = build(sessionmaker, tmp_path, models)
    task_id = await make_task(sessionmaker, "долго")
    await settle(worker, rounds=3)
    live = actuator.live_run_ids()
    assert len(live) == 1

    clock = [0.0]
    worker.stop_participant._clock = lambda: clock[0]
    await configure_others(sessionmaker)
    await worker.stop_participant.start()
    await request_stop(sessionmaker)
    try:
        await worker.stop_participant.tick()
        ack = next(a for a in (await barrier_of(sessionmaker)).acks if a.participant == PARTICIPANT)
        assert ack.state is AckState.degraded and ack.pending_refs == live  # пока цикл жив, подтверждение честно «не остановлено»

        clock[0] = 100.0  # срок на самостоятельное завершение вышел
        await worker.stop_participant.tick()
        ack = next(a for a in (await barrier_of(sessionmaker)).acks if a.participant == PARTICIPANT)
        assert ack.state is AckState.stopped and ack.pending_refs == [] and actuator.live_run_ids() == []
    finally:
        models.gates["долго"].set()
        await worker.stop_participant.aclose()
    assert task_id


async def test_only_the_leader_acknowledges(sessionmaker, tmp_path):
    await prepare(sessionmaker)
    worker, _ = build(sessionmaker, tmp_path, Models())
    await configure_others(sessionmaker)
    await worker.stop_participant.start()
    await request_stop(sessionmaker)
    try:
        assert worker._leadership is None and await worker.stop_participant.tick() is None  # не лидер: молчит, барьер ждёт лидера
        assert all(a.participant != PARTICIPANT for a in (await barrier_of(sessionmaker)).acks)
    finally:
        await worker.stop_participant.aclose()


async def test_a_process_with_a_stale_view_of_leadership_cannot_confirm_stopped(sessionmaker, owner_sessionmaker, tmp_path):
    await prepare(sessionmaker)
    worker, _ = build(sessionmaker, tmp_path, Models())
    await lead(worker)
    await configure_others(sessionmaker)
    await worker.stop_participant.start()
    await request_stop(sessionmaker)
    try:
        async with transaction(owner_sessionmaker) as session:  # лидерство перехватил другой процесс; наш ещё считает себя лидером
            await session.execute(text("UPDATE leader_leases SET holder_id = gen_random_uuid(), leader_epoch = leader_epoch + 1"))
        assert worker._leadership is not None
        assert await worker.stop_participant.tick() is None
        assert all(a.participant != PARTICIPANT for a in (await barrier_of(sessionmaker)).acks)
    finally:
        await worker.stop_participant.aclose()


async def test_a_participant_that_is_not_configured_cannot_replace_its_honest_degraded_ack(sessionmaker):
    barrier = await request_stop(sessionmaker)  # ни один участник не настроен: у каждого обязательного уже есть честный degraded
    assert {a.state for a in barrier.acks} == {AckState.degraded}
    with pytest.raises(SwarmError) as refused:
        async with transaction(sessionmaker) as session:
            await stop.acknowledge(
                session, participant="sandbox_actuator", barrier_id=uuid.UUID(barrier.barrier_id), stop_epoch=int(barrier.stop_epoch),
                state=AckState.stopped, pending_refs=[],
            )
    assert refused.value.code is ErrorCode.state_conflict
    assert {a.state for a in (await barrier_of(sessionmaker)).acks} == {AckState.degraded}


async def test_the_worker_registers_the_participant_when_it_runs(sessionmaker, owner_sessionmaker, tmp_path):
    await prepare(sessionmaker)
    worker, _ = build(sessionmaker, tmp_path, Models())
    runner = asyncio.create_task(worker.run())
    try:
        for _ in range(50):
            async with transaction(owner_sessionmaker) as session:
                configured = (await session.execute(text("SELECT configured FROM stop_participants WHERE name = 'agent_runtime'"))).scalar_one()
            if configured:
                break
            await asyncio.sleep(0.05)
        assert configured is True
    finally:
        worker.stop()
        await asyncio.wait_for(runner, 10)


async def test_a_launch_that_loses_the_race_with_stop_never_starts_the_agent_loop(sessionmaker, tmp_path):
    await prepare(sessionmaker)
    models = Models()
    models.scripts["гонка"] = [j(action="finish", outcome="completed", summary="не должно исполниться")]
    worker, actuator = build(sessionmaker, tmp_path, models)
    await make_task(sessionmaker, "гонка")
    real_launch, seen = actuator._launch, {}

    async def stop_first(started, candidate):
        seen["launching"] = actuator.live_run_ids()  # пока запуск готовится, СТОП не должен видеть «живых нет»
        await request_stop(sessionmaker)  # СТОП успевает между фиксацией запуска и стартом цикла
        seen["outcome"] = await real_launch(started, candidate)
        return seen["outcome"]

    actuator._launch = stop_first
    await worker.tick()
    assert seen["outcome"].kind == "not_started" and models.calls == 0 and actuator._live == {}
    assert len(seen["launching"]) == 1


async def test_reaper_never_confirms_a_run_it_did_not_launch(sessionmaker, tmp_path):
    """Чужой stopping-run не должен подтверждаться этим actuator'ом: иначе можно «остановить» живой процесс другого worker'а."""
    await prepare(sessionmaker)
    _, actuator = build(sessionmaker, tmp_path, Models())
    run = await start_run(sessionmaker)
    async with transaction(sessionmaker) as session:
        await session.execute(text("UPDATE agent_runs SET status = 'stopping' WHERE run_id = :run"), {"run": uuid.UUID(run.run_id)})
    report = await actuator.reap()
    assert report["stopped"] == []
    async with transaction(sessionmaker) as session:
        status = (await session.execute(text("SELECT status FROM agent_runs WHERE run_id = :run"), {"run": uuid.UUID(run.run_id)})).scalar_one()
    assert status == "stopping"


async def test_finished_releasing_leases_are_confirmed_after_process_loss(sessionmaker, tmp_path):
    """Падение между finished и подтверждением release не должно оставлять lease в releasing навсегда."""
    await prepare(sessionmaker)
    worker, _ = build(sessionmaker, tmp_path, Models())
    await lead(worker)
    run = await start_run(sessionmaker, holder_id=worker.holder_id, prepare_dispatch=False)
    async with transaction(sessionmaker) as session:
        lease = next(item for item in await resources.list_leases(session, run_id=run.run_id)
                     if item.kind.value == "executor")
        await resources.activate(
            session, lease.resource_lease_id, expected_revision=lease.revision,
            physical_ref=f"inproc:{run.run_id}",
        )
        await resources.begin_release_for_run(session, run.run_id)
        await session.execute(text("UPDATE agent_runs SET status = 'finished', finished_at = now() WHERE run_id = :run"),
                              {"run": uuid.UUID(run.run_id)})

    class EmptyInventory:
        async def list_containers(self):
            return []
        async def kill(self, physical_ref):
            return True

    released = await recovery.release_finished_leases(sessionmaker, worker._leadership, EmptyInventory())
    assert str(lease.resource_lease_id) in released
    async with transaction(sessionmaker) as session:
        states = [item.state.value for item in await resources.list_leases(
            session, run_id=run.run_id, include_released=True)]
    assert states == ["released"]


async def test_resource_keeper_renews_while_the_main_tick_is_stalled(sessionmaker, tmp_path):
    """Долгий tick не должен оставлять resource lease без продления: иначе живой run станет orphaned."""
    await prepare(sessionmaker)
    worker, _ = build(sessionmaker, tmp_path, Models())
    await lead(worker)
    calls = [0]

    async def counted():
        calls[0] += 1
        return 1

    worker._renew_resources = counted

    async def stalled_tick():
        await asyncio.sleep(0.4)

    worker.tick = stalled_tick
    worker._interval = 0.05
    runner = asyncio.create_task(worker.run())
    try:
        await asyncio.sleep(1.2)  # keeper ограничен снизу 0.5s
        assert calls[0] >= 2  # keeper продлевал ресурс, хотя tick завис
    finally:
        worker.stop()
        await asyncio.wait_for(runner, 2)


async def test_leader_keeper_renews_while_the_main_tick_is_stalled(sessionmaker, owner_sessionmaker, tmp_path):
    """Долгий dispatch не должен оставлять лидерский lease без продления: иначе живые run'ы получат stale_run."""
    await prepare(sessionmaker)
    worker, _ = build(sessionmaker, tmp_path, Models())
    await lead(worker)
    epoch = worker._leadership.leader_epoch

    async def stalled_tick():
        await asyncio.sleep(0.4)

    worker.tick = stalled_tick
    worker._interval = 0.05
    runner = asyncio.create_task(worker.run())
    try:
        await asyncio.sleep(0.2)
        async with transaction(owner_sessionmaker) as session:
            row = (await session.execute(text(
                "SELECT leader_epoch, expires_at > clock_timestamp() FROM leader_leases WHERE name = 'orchestrator'"
            ))).one()
        assert row[0] == epoch and row[1] is True  # keeper продлил lease, хотя tick не вызывал _lead
        assert worker._leadership is not None and worker._leadership.leader_epoch == epoch
    finally:
        worker.stop()
        await asyncio.wait_for(runner, 2)
