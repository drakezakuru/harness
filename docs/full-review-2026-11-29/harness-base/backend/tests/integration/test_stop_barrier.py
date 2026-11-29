"""C15 (→ B16): барьер СТОП — подтверждения участников, степени «остановлено», снятие, гонки."""

import asyncio
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task, TaskHold
from swarmdeck.services import leases, operations, stop, system, tasks
from swarmdeck.testing.factories import digest
from swarmdeck.testing.hosts import prepare_host
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.c15_system import AckState, BarrierState, StopReason
from swarmdeck.wire.enums import OperationKind, OperationSafety
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

REQUIRED = ["agent_runtime", "gateway", "sandbox_actuator"]


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def configure(sessionmaker, *, skip=()):
    async with transaction(sessionmaker) as session:
        for name in REQUIRED:
            if name not in skip:
                await stop.configure_participant(session, name, configured=True)


async def request(sessionmaker, **kw):
    async with transaction(sessionmaker) as session:
        return await stop.request_stop(session, **kw)


async def ack(sessionmaker, participant, barrier, state=AckState.stopped, *, epoch=None, refs=()):
    async with transaction(sessionmaker) as session:
        return await stop.acknowledge(
            session, participant=participant, barrier_id=uuid.UUID(barrier.barrier_id),
            stop_epoch=int(barrier.stop_epoch) if epoch is None else epoch, state=state,
            pending_refs=list(refs),
        )


async def ack_all(sessionmaker, barrier):
    result = barrier
    for name in REQUIRED:
        result = await ack(sessionmaker, name, barrier)
    return result


async def snapshot(sessionmaker):
    async with transaction(sessionmaker) as session:
        return await stop.get_system_snapshot(session)


async def resume(sessionmaker, barrier, revision=None):
    async with transaction(sessionmaker) as session:
        control = await system.get_system_control(session)
        return await stop.resume(
            session, barrier_id=uuid.UUID(barrier.barrier_id), expected_revision=revision or control.revision
        )


async def expect(code: ErrorCode, coro) -> SwarmError:
    with pytest.raises(SwarmError) as caught:
        await coro
    assert caught.value.code is code, caught.value
    return caught.value


async def test_stop_pauses_everything_first_and_becomes_stopped_only_after_all_acks(sessionmaker):
    run = await start_run(sessionmaker)
    await configure(sessionmaker)
    barrier, created = await request(sessionmaker)

    assert created and barrier.state is BarrierState.requested
    assert barrier.required_participants == REQUIRED and barrier.acks == []
    assert barrier.stop_epoch == "1" and barrier.reason is StopReason.owner_stop
    uuid.UUID(barrier.system_hold_id)
    view = await snapshot(sessionmaker)
    assert view.paused and view.stop_epoch == "1" and view.stop_barrier.state is BarrierState.requested
    assert [h.kind.value for h in view.holds] == ["system"] and view.holds[0].hold_id == barrier.system_hold_id

    async with sessionmaker() as session:  # эпоха и hold зафиксированы ДО подтверждений участников
        task = (await session.execute(select(Task).where(Task.id == uuid.UUID(run.task_id)))).scalar_one()
        holds = (await session.execute(select(TaskHold))).scalars().all()
    assert task.state == "paused" and [h.kind for h in holds] == ["system"] and holds[0].stop_epoch == 1
    async with transaction(sessionmaker) as session:
        await expect(ErrorCode.stale_run, leases.heartbeat(session, run.run_token))

    one = await ack(sessionmaker, "gateway", barrier)
    two = await ack(sessionmaker, "sandbox_actuator", barrier)
    assert one.state is two.state is BarrierState.in_progress and two.completed_at is None
    done = await ack(sessionmaker, "agent_runtime", barrier)
    assert done.state is BarrierState.stopped and done.completed_at is not None
    assert {a.participant for a in done.acks} == set(REQUIRED) and all(a.state is AckState.stopped for a in done.acks)

    from swarmdeck.wire.types import parse_time

    assert parse_time(done.completed_at) - parse_time(done.requested_at) < timedelta(seconds=5)  # цель C15 <5 с


async def test_concurrent_stop_commands_share_one_barrier_and_one_epoch(sessionmaker):
    await configure(sessionmaker)
    results = await asyncio.gather(*[request(sessionmaker) for _ in range(5)])
    assert sum(created for _, created in results) == 1
    assert len({b.barrier_id for b, _ in results}) == 1
    view = await snapshot(sessionmaker)
    assert view.stop_epoch == "1" and view.stop_barrier.barrier_id == results[0][0].barrier_id


async def test_unconfigured_required_participant_makes_the_result_degraded_not_green(sessionmaker):
    await configure(sessionmaker, skip=("sandbox_actuator",))
    barrier, _ = await request(sessionmaker)
    assert [(a.participant, a.state) for a in barrier.acks] == [("sandbox_actuator", AckState.degraded)]
    assert barrier.state is BarrierState.in_progress  # степень «выполняется»: остальные ещё не подтвердили

    await ack(sessionmaker, "gateway", barrier)
    final = await ack(sessionmaker, "agent_runtime", barrier)
    assert final.state is BarrierState.degraded and final.completed_at is not None
    await expect(ErrorCode.state_conflict, resume(sessionmaker, final))  # degraded не снимается без сверки

    async with transaction(sessionmaker) as session:
        await stop.configure_participant(session, "sandbox_actuator", configured=True)
    healed = await ack(sessionmaker, "sandbox_actuator", final)  # участник восстановился и подтвердил
    assert healed.state is BarrierState.stopped


async def test_deadline_without_acks_degrades_and_a_late_ack_recovers(sessionmaker):
    await configure(sessionmaker)
    barrier, _ = await request(sessionmaker, deadline=timedelta(0))
    assert barrier.state is BarrierState.degraded and barrier.acks == []
    view = await snapshot(sessionmaker)
    assert view.stop_barrier.state is BarrierState.degraded
    await ack(sessionmaker, "gateway", barrier)
    await ack(sessionmaker, "sandbox_actuator", barrier)
    assert (await ack_all(sessionmaker, barrier)).state is BarrierState.stopped


async def test_reaper_persists_degraded_after_the_deadline(sessionmaker):
    await configure(sessionmaker)
    barrier, _ = await request(sessionmaker)
    assert barrier.state is BarrierState.requested
    async with transaction(sessionmaker) as session:
        assert await stop.reap_expired(session) == 0
    async with transaction(sessionmaker) as session:  # срок сдвигаем в прошлое, а не ждём: ожидание зависело от нагрузки машины
        await session.execute(text("UPDATE stop_barriers SET deadline_at = now() - interval '1 second'"))
    async with transaction(sessionmaker) as session:
        assert await stop.reap_expired(session) == 1
    async with transaction(sessionmaker) as session:
        assert await stop.reap_expired(session) == 0
    async with sessionmaker() as session:
        state = (await session.execute(text("SELECT state, completed_at IS NOT NULL FROM stop_barriers"))).one()
    assert tuple(state) == ("degraded", True)


async def test_a_participant_can_report_pending_work_and_degraded(sessionmaker):
    await configure(sessionmaker)
    barrier, _ = await request(sessionmaker)
    stream = uuid.uuid4()
    await ack(sessionmaker, "gateway", barrier, AckState.degraded, refs=[stream])
    await ack(sessionmaker, "sandbox_actuator", barrier)
    final = await ack(sessionmaker, "agent_runtime", barrier)
    assert final.state is BarrierState.degraded
    assert next(a for a in final.acks if a.participant == "gateway").pending_refs == [str(stream)]


async def test_a_stopped_ack_with_pending_work_is_a_contradiction_and_cannot_close_the_barrier(sessionmaker):
    await configure(sessionmaker)
    barrier, _ = await request(sessionmaker)
    with pytest.raises(SwarmError) as refused:
        await ack(sessionmaker, "gateway", barrier, AckState.stopped, refs=[uuid.uuid4()])
    assert refused.value.code is ErrorCode.validation_error and refused.value.field_errors[0].field == "pending_refs"
    await ack(sessionmaker, "sandbox_actuator", barrier)
    final = await ack(sessionmaker, "agent_runtime", barrier)
    assert final.state is not BarrierState.stopped  # шлюз так и не подтвердил: барьер не закрыт обманом


async def test_acks_are_bound_to_the_epoch_the_barrier_and_the_registry(sessionmaker):
    await configure(sessionmaker)
    barrier, _ = await request(sessionmaker)
    await expect(ErrorCode.state_conflict, ack(sessionmaker, "gateway", barrier, epoch=999))
    await expect(ErrorCode.forbidden, ack(sessionmaker, "not_a_participant", barrier))
    async with transaction(sessionmaker) as session:
        await expect(
            ErrorCode.not_found,
            stop.acknowledge(session, participant="gateway", barrier_id=uuid.uuid4(), stop_epoch=1,
                             state=AckState.stopped, pending_refs=[]),
        )
    assert (await ack(sessionmaker, "browser_broker", barrier)).state is BarrierState.requested  # необязательный не считается


async def test_resume_needs_confirmed_stop_fresh_readiness_and_current_revision(sessionmaker):
    await configure(sessionmaker)
    barrier, _ = await request(sessionmaker)
    await expect(ErrorCode.state_conflict, resume(sessionmaker, barrier))  # ещё не подтверждено
    done = await ack_all(sessionmaker, barrier)

    await expect(ErrorCode.stale_revision, resume(sessionmaker, done, revision="999"))
    await expect(ErrorCode.network_not_ready, resume(sessionmaker, done))  # readiness не выдан
    async with transaction(sessionmaker) as session:
        control = await system.get_system_control(session)
        await system.set_dispatch_ready(session, expected_revision=control.revision, ready=True)
    await expect(ErrorCode.network_not_ready, resume(sessionmaker, done))  # одного флага мало: нужна действующая готовность сети (C14)
    async with transaction(sessionmaker) as session:
        await prepare_host(session)
    await expect(
        ErrorCode.not_found,
        resume(sessionmaker, type("B", (), {"barrier_id": str(uuid.uuid4())})()),
    )
    view = await resume(sessionmaker, done)
    assert view.paused is False and view.stop_barrier is None and view.holds == []
    assert view.stop_epoch == "1"  # эпоха не уменьшается
    await expect(ErrorCode.state_conflict, resume(sessionmaker, done))  # повторное снятие

    again, created = await request(sessionmaker)
    assert created and again.stop_epoch == "2" and again.barrier_id != barrier.barrier_id


async def test_resume_restores_tasks_but_never_revives_old_tokens(sessionmaker):
    run = await start_run(sessionmaker)
    await configure(sessionmaker)
    barrier, _ = await request(sessionmaker)
    await resume(sessionmaker, await ack_all(sessionmaker, barrier))
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, run.task_id)
        await expect(ErrorCode.stale_run, leases.heartbeat(session, run.run_token))
    assert snap.state.value == "queued" and snap.holds == []


async def test_new_work_is_refused_while_stopped_but_cancel_and_reads_work(sessionmaker):
    run = await start_run(sessionmaker)
    await configure(sessionmaker)
    async with transaction(sessionmaker) as session:
        op = await operations.prepare(
            session, kind=OperationKind.fetch, safety=OperationSafety.read_only,
            logical_action_key="fetch:1", arguments_hash=digest("x"), task_id=uuid.UUID(run.task_id),
        )
    await request(sessionmaker)

    async with transaction(sessionmaker) as session:
        await expect(ErrorCode.system_paused, tasks.create_task(session, goal="новая", created_by=uuid.uuid4()))
    async with transaction(sessionmaker) as session:
        await expect(
            ErrorCode.system_paused,
            operations.dispatch(session, op.attempt.attempt_id, expected_revision=op.operation.revision),
        )
    async with transaction(sessionmaker) as session:
        current = await tasks.get_task_snapshot(session, run.task_id)  # чтение доступно
        cancelled = await tasks.cancel_task(session, run.task_id, expected_revision=current.revision)
    assert cancelled.state.value == "cancelled"


async def test_events_trace_the_stop(sessionmaker, recorded_events):
    await configure(sessionmaker)
    barrier, _ = await request(sessionmaker)
    await ack_all(sessionmaker, barrier)
    kinds = [e.event_type for e in recorded_events if e.entity_type == "stop_barrier"]
    assert kinds[0] == "system.stop_requested"
    assert kinds.count("system.stop_ack") == 3 and kinds[-1] == "system.stopped"
    assert "system.stop_in_progress" in kinds
    assert all(set(e.payload) <= {"state", "stop_epoch", "participant"} for e in recorded_events if e.entity_type == "stop_barrier")


async def test_database_allows_one_active_barrier_and_resume_only_when_stopped(sessionmaker, owner_sessionmaker):
    await configure(sessionmaker)
    barrier, _ = await request(sessionmaker)
    insert = (
        "INSERT INTO stop_barriers (barrier_id, stop_epoch, restore_epoch, reason, state, deadline_at, "
        "required_participants, system_hold_id) VALUES (gen_random_uuid(), 99, 0, 'owner_stop', 'requested', "
        "now(), '{gateway}', gen_random_uuid())"
    )
    with pytest.raises(DBAPIError):  # второй активный барьер
        async with transaction(owner_sessionmaker) as session:
            await session.execute(text(insert))
    with pytest.raises(DBAPIError):  # resumed_at у не-stopped
        async with transaction(owner_sessionmaker) as session:
            await session.execute(text("UPDATE stop_barriers SET resumed_at = now()"))
    with pytest.raises(DBAPIError):  # подтверждение незарегистрированного участника
        async with transaction(owner_sessionmaker) as session:
            await session.execute(
                text("INSERT INTO stop_acks (barrier_id, participant, stop_epoch, state) VALUES (:b, 'ghost', 1, 'stopped')"),
                {"b": uuid.UUID(barrier.barrier_id)},
            )
    with pytest.raises(DBAPIError):  # runtime не удаляет барьеры
        async with transaction(sessionmaker) as session:
            await session.execute(text("DELETE FROM stop_barriers"))


async def test_stop_while_paused_by_something_else_is_a_conflict_not_a_fake_barrier(sessionmaker):
    await configure(sessionmaker)
    async with transaction(sessionmaker) as session:
        control = await system.get_system_control(session)
        await system.pause_system(session, expected_revision=control.revision, reason="ручная пауза")
    await expect(ErrorCode.state_conflict, request(sessionmaker))
