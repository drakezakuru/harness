"""leases.start_task: запуск отказывает на каждом нарушенном условии и ничего не создаёт."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from test_tasks_lifecycle import _create_task, _prepare_dispatch, _started_kwargs

from swarmdeck.core.models.core import AgentRun, LeaderLease
from swarmdeck.services import leases, system, tasks
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def runs(session):
    return await session.scalar(select(func.count()).select_from(AgentRun))


async def start(session, created, holder, **over):
    kwargs = {**_started_kwargs(holder), **over}
    revision = kwargs.pop("expected_revision", created.revision)
    return await leases.start_task(session, created.task_id, expected_revision=revision, **kwargs)


async def refused(session, created, holder, *codes, **over):
    with pytest.raises(SwarmError) as info:
        await start(session, created, holder, **over)
    assert info.value.code in codes, info.value.code
    assert await runs(session) == 0  # отказ не оставляет следов запуска


async def test_the_baseline_start_creates_exactly_one_run(sessionmaker):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _prepare_dispatch(session, holder)
        created = await _create_task(session)
        started = await start(session, created, holder)
        assert started.run_id and await runs(session) == 1


@pytest.mark.parametrize(
    "over",
    [
        {"adapter_digest": "не-дайджест"}, {"adapter_digest": None}, {"prompt_bundle_id": "не-uuid"}, {"holder_id": "не-uuid"},
        {"policy_revision": 0}, {"policy_revision": True}, {"policy_revision": "1"},
        {"capabilities": "children.spawn"}, {"capabilities": [""]}, {"capabilities": [5]}, {"capabilities": None},
    ],
    ids=str,
)
async def test_malformed_input_is_refused_before_anything_is_locked_or_written(sessionmaker, over):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _prepare_dispatch(session, holder)
        created = await _create_task(session)
        await refused(session, created, holder, ErrorCode.validation_error, **over)


async def test_a_stale_expected_revision_is_refused_with_the_current_one(sessionmaker):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _prepare_dispatch(session, holder)
        created = await _create_task(session)
        with pytest.raises(SwarmError) as info:
            await start(session, created, holder, expected_revision="999")
        assert info.value.code == ErrorCode.stale_revision and info.value.current_revision == created.revision


async def test_a_paused_system_and_a_not_ready_dispatch_stop_every_start(sessionmaker):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _prepare_dispatch(session, holder)
        created = await _create_task(session)
        control = await system.get_system_control(session)
        await system.set_dispatch_ready(session, expected_revision=control.revision, ready=False)
        await refused(session, created, holder, ErrorCode.authority_unavailable)
        control = await system.get_system_control(session)
        await system.set_dispatch_ready(session, expected_revision=control.revision, ready=True)
        control = await system.get_system_control(session)
        await system.pause_system(session, expected_revision=control.revision, reason="тест")
        fresh = await tasks.get_task_snapshot(session, created.task_id)  # пауза системы сама меняет ревизию задачи
        await refused(session, created, holder, ErrorCode.system_paused, expected_revision=fresh.revision)


async def test_a_task_that_is_not_queued_cannot_be_started_twice(sessionmaker):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _prepare_dispatch(session, holder)
        created = await _create_task(session)
        await start(session, created, holder)
        current = await tasks.get_task_snapshot(session, created.task_id)
        with pytest.raises(SwarmError) as info:
            await start(session, created, holder, expected_revision=current.revision)
        assert info.value.code == ErrorCode.state_conflict and await runs(session) == 1


async def test_a_held_or_unsatisfied_waiting_task_is_not_started(sessionmaker):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _prepare_dispatch(session, holder)
        created = await _create_task(session)
        paused = await tasks.pause_task(session, created.task_id, expected_revision=created.revision, reason="удержание")
        with pytest.raises(SwarmError) as info:
            await start(session, created, holder, expected_revision=paused.task.revision)
        assert info.value.code == ErrorCode.state_conflict and await runs(session) == 0


async def test_a_capability_above_the_childs_ceiling_is_refused(sessionmaker):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _prepare_dispatch(session, holder)
        parent = await _create_task(session)
        parent_run = await start(session, parent, holder)
        from swarmdeck.services import leases as lease_service

        await lease_service.heartbeat(session, parent_run.run_token)
        running = await tasks.get_task_snapshot(session, parent.task_id)
        spawned = await tasks.spawn_child(
            session, parent.task_id, run_id=parent_run.run_id, run_token=parent_run.run_token, expected_revision=running.revision,
            child_request_id=uuid.uuid4(), role="finder", goal="Искать данные", capabilities=["children.spawn"],
        )
        child = spawned.child_task
        with pytest.raises(SwarmError) as info:
            await leases.start_task(
                session, child.task_id, expected_revision=child.revision, holder_id=holder, prompt_bundle_id=uuid.uuid4(),
                adapter_digest=_started_kwargs(holder)["adapter_digest"], capabilities=["children.spawn", "llm.paid"],
            )
        assert info.value.code == ErrorCode.forbidden
        assert await runs(session) == 1  # только запуск родителя


async def test_an_expired_or_foreign_leader_lease_forbids_starting(sessionmaker):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _prepare_dispatch(session, holder)
        created = await _create_task(session)
        lease = await session.scalar(select(LeaderLease).where(LeaderLease.name == "orchestrator"))
        lease.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        await session.flush()
        await refused(session, created, holder, ErrorCode.authority_unavailable, ErrorCode.stale_run, ErrorCode.forbidden, ErrorCode.state_conflict)
        lease.expires_at = datetime.now(UTC) + timedelta(minutes=10)
        await session.flush()
        await refused(session, created, uuid.uuid4(), ErrorCode.authority_unavailable, ErrorCode.stale_run, ErrorCode.forbidden, ErrorCode.state_conflict)
        assert (await start(session, created, holder)).run_id  # настоящий держатель с живой арендой проходит
