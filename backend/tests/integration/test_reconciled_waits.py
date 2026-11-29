"""Ожидание `reconciliation` не вечно: сверенная операция (или отсутствие настоящей операции и живых запусков) возвращает задачу в очередь."""

import uuid

import pytest
from sqlalchemy import text
from test_orchestrator import FakeActuator, FakePlanner, boot, enqueue, leader, task_state

from swarmdeck.core.db import transaction
from swarmdeck.services import operations, orchestrator, recovery, tasks
from swarmdeck.services.orchestrator import LaunchOutcome
from swarmdeck.testing.factories import digest
from swarmdeck.wire.enums import OperationKind, OperationSafety

pytestmark = pytest.mark.pg


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def waiting_after_unknown_launch(sessionmaker, owner_sessionmaker, *, real_operation):
    await boot(sessionmaker)
    _, lead = await leader(sessionmaker)
    (task,) = await enqueue(sessionmaker, owner_sessionmaker, (1, 0))
    operation_id = uuid.uuid4()
    if real_operation:
        async with transaction(sessionmaker) as session:
            prepared = await operations.prepare(
                session, kind=OperationKind.host_control, safety=OperationSafety.read_only,
                logical_action_key=f"start:{uuid.uuid4()}", arguments_hash=digest("start"), task_id=uuid.UUID(task),
            )
        operation_id = prepared.operation.operation_id
    actuator = FakeActuator(sessionmaker, outcomes={task: LaunchOutcome("unknown", "ответ actuator'а потерян", operation_id)})
    await orchestrator.dispatch_cycle(sessionmaker, lead, FakePlanner(), actuator)
    assert await task_state(sessionmaker, task) == "waiting"
    return lead, task, operation_id


async def test_a_settled_real_operation_releases_the_wait_and_an_unsettled_one_does_not(sessionmaker, owner_sessionmaker):
    lead, task, operation_id = await waiting_after_unknown_launch(sessionmaker, owner_sessionmaker, real_operation=True)
    assert await recovery.release_reconciled(sessionmaker, lead) == []  # операция ещё не сверена
    assert await task_state(sessionmaker, task) == "waiting"

    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE external_operations SET state = 'succeeded' WHERE operation_id = :o"), {"o": operation_id})
    assert await recovery.release_reconciled(sessionmaker, lead) == [task]
    assert await task_state(sessionmaker, task) == "queued"
    assert await recovery.release_reconciled(sessionmaker, lead) == []  # повторный проход ничего не делает


async def test_a_wait_without_a_real_operation_is_released_only_when_no_run_of_the_task_is_alive(sessionmaker, owner_sessionmaker):
    lead, task, _ = await waiting_after_unknown_launch(sessionmaker, owner_sessionmaker, real_operation=False)
    async with transaction(sessionmaker) as session:
        live = (await session.execute(text("SELECT status FROM agent_runs WHERE task_id = :t"), {"t": uuid.UUID(task)})).scalars().all()
    if "stopping" in live:  # запуск ещё гасится: контейнер мог остаться, ждём
        assert await recovery.release_reconciled(sessionmaker, lead) == []
        async with transaction(owner_sessionmaker) as session:
            await session.execute(text("UPDATE agent_runs SET status = 'cancelled', finished_at = now() WHERE task_id = :t"), {"t": uuid.UUID(task)})
    assert await recovery.release_reconciled(sessionmaker, lead) == [task]
    assert await task_state(sessionmaker, task) == "queued"


async def test_a_paused_system_or_a_stale_leader_never_releases_a_wait(sessionmaker, owner_sessionmaker):
    lead, task, operation_id = await waiting_after_unknown_launch(sessionmaker, owner_sessionmaker, real_operation=True)
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE external_operations SET state = 'failed' WHERE operation_id = :o"), {"o": operation_id})
        await session.execute(text("UPDATE system_control SET paused = true"))
    assert await recovery.release_reconciled(sessionmaker, lead) == [] and await task_state(sessionmaker, task) == "waiting"
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE system_control SET paused = false"))
    stale = orchestrator.Leadership(lead.holder_id, lead.leader_epoch + 9, lead.expires_at)
    assert await recovery.release_reconciled(sessionmaker, stale) == [] and await task_state(sessionmaker, task) == "waiting"
    assert await recovery.release_reconciled(sessionmaker, lead) == [task]


async def test_release_is_refused_for_unknown_and_already_satisfied_waits(sessionmaker, owner_sessionmaker):
    lead, task, _ = await waiting_after_unknown_launch(sessionmaker, owner_sessionmaker, real_operation=True)
    async with transaction(sessionmaker) as session:
        wait_id = (await session.execute(text("SELECT wait_id FROM task_waits WHERE task_id = :t"), {"t": uuid.UUID(task)})).scalar_one()
        assert await tasks.release_reconciled_wait(session, uuid.UUID(task), wait_id=uuid.uuid4()) is False
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE task_waits SET satisfied = true, satisfied_at = now() WHERE wait_id = :w"), {"w": wait_id})
    async with transaction(sessionmaker) as session:
        assert await tasks.release_reconciled_wait(session, uuid.UUID(task), wait_id=wait_id) is False


async def test_a_wait_left_on_an_interrupted_read_only_call_is_released_but_a_host_launch_is_not(sessionmaker, owner_sessionmaker):
    lead, task, operation_id = await waiting_after_unknown_launch(sessionmaker, owner_sessionmaker, real_operation=True)
    assert await recovery.release_reconciled(sessionmaker, lead) == []  # запуск хоста (host_control) без сверки не повторяется
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE external_operations SET kind = 'llm' WHERE operation_id = :o"), {"o": operation_id})
    assert await recovery.release_reconciled(sessionmaker, lead) == [task]
    assert await task_state(sessionmaker, task) == "queued"
