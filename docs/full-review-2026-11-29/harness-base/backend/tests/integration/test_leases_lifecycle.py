from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, text

from swarmdeck.core.models.core import AgentCheckpoint, AgentRun, LeaderLease
from swarmdeck.services import leases, system, tasks
from swarmdeck.testing.factories import digest
from swarmdeck.testing.hosts import prepare_host
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg


async def _dispatch(session, holder_id: uuid.UUID) -> None:
    session.add(
        LeaderLease(
            name="orchestrator",
            holder_id=holder_id,
            leader_epoch=7,
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
            revision=1,
        )
    )
    await session.flush()
    await system.set_dispatch_ready(session, expected_revision="1", ready=True)
    await prepare_host(session)


async def _create(session):
    return await tasks.create_task(
        session, goal="Синтетический lease тест", created_by=uuid.uuid4()
    )


async def _start(session, task_id: str, revision: str, holder: uuid.UUID):
    return await leases.start_task(
        session,
        task_id,
        expected_revision=revision,
        holder_id=holder,
        prompt_bundle_id=uuid.uuid4(),
        adapter_digest=digest("lease-test-adapter"),
    )


async def test_old_run_cannot_authenticate_or_write_checkpoint_after_rotation(
    sessionmaker, recorded_events
):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _dispatch(session, holder)
        created = await _create(session)
        old = await _start(session, created.task_id, created.revision, holder)
        await leases.heartbeat(session, old.run_token)
        current = await tasks.get_task_snapshot(session, created.task_id)
        paused = await tasks.pause_task(
            session, created.task_id, expected_revision=current.revision, reason="rotate run"
        )
        queued = await tasks.resume_task(
            session,
            created.task_id,
            expected_revision=paused.task.revision,
            hold_id=paused.hold.hold_id,
        )
        await leases.confirm_run_stopped(session, old.run_id)
        new = await _start(session, created.task_id, queued.revision, holder)
        assert new.run_id != old.run_id
        latest = await tasks.get_task_snapshot(session, created.task_id)

        with pytest.raises(SwarmError) as auth_error:
            await leases.authenticate_run(
                session, run_id=old.run_id, run_token=old.run_token
            )
        assert auth_error.value.code == ErrorCode.stale_run
        with pytest.raises(SwarmError) as checkpoint_error:
            await leases.record_checkpoint(
                session,
                run_id=old.run_id,
                run_token=old.run_token,
                expected_revision=latest.revision,
            )
        assert checkpoint_error.value.code == ErrorCode.stale_run
        with pytest.raises(SwarmError) as heartbeat_error:
            await leases.heartbeat(session, old.run_token)
        assert heartbeat_error.value.code == ErrorCode.stale_run
        count = await session.scalar(select(func.count()).select_from(AgentCheckpoint))
        assert count == 0
        saved = await session.get(AgentRun, uuid.UUID(old.run_id))
        assert saved is not None and saved.token_hash != old.run_token


async def test_expired_lease_is_rejected_using_database_time(sessionmaker, recorded_events):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _dispatch(session, holder)
        created = await _create(session)
        started = await _start(session, created.task_id, created.revision, holder)
        await session.execute(
            text(
                "UPDATE agent_runs SET expires_at = clock_timestamp() - interval '1 second' "
                "WHERE run_id = :run_id"
            ),
            {"run_id": uuid.UUID(started.run_id)},
        )
        with pytest.raises(SwarmError) as caught:
            await leases.heartbeat(session, started.run_token)
        assert caught.value.code == ErrorCode.stale_run
        count = await session.scalar(
            select(func.count())
            .select_from(AgentCheckpoint)
            .where(AgentCheckpoint.run_id == uuid.UUID(started.run_id))
        )
        assert count == 0


async def test_starting_outcomes_cover_queued_failed_and_reconciliation(
    sessionmaker, recorded_events
):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _dispatch(session, holder)

        not_started_task = await _create(session)
        first = await _start(session, not_started_task.task_id, not_started_task.revision, holder)
        queued = await leases.record_start_outcome(
            session,
            not_started_task.task_id,
            run_id=first.run_id,
            expected_revision="2",
            outcome="not_started",
        )
        assert queued.state == "queued" and queued.active_run_id is None
        assert queued.revision == "3"

        failed_task = await _create(session)
        failed_run = await _start(session, failed_task.task_id, failed_task.revision, holder)
        failed = await leases.record_start_outcome(
            session,
            failed_task.task_id,
            run_id=failed_run.run_id,
            expected_revision="2",
            outcome="failed",
            reason="Launcher confirmed failure",
        )
        assert failed.state == "failed" and failed.result_outcome == "failed"
        result = await tasks.get_task_result(session, failed_task.task_id)
        assert result is not None and result.reason == "Launcher confirmed failure"

        unknown_task = await _create(session)
        unknown_run = await _start(session, unknown_task.task_id, unknown_task.revision, holder)
        operation_id = uuid.uuid4()
        unknown = await leases.record_start_outcome(
            session,
            unknown_task.task_id,
            run_id=unknown_run.run_id,
            expected_revision="2",
            outcome="unknown",
            operation_id=operation_id,
        )
        assert unknown.state == "waiting" and unknown.wait is not None
        assert unknown.wait.reason == "reconciliation"
        assert unknown.wait.operation_id == str(operation_id)


async def test_global_pause_blocks_dispatch(sessionmaker, recorded_events):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _dispatch(session, holder)
        created = await _create(session)
        control = await system.get_system_control(session)
        paused = await system.pause_system(
            session, expected_revision=control.revision, reason="system stop"
        )
        task = await tasks.get_task_snapshot(session, created.task_id)
        with pytest.raises(SwarmError) as caught:
            await _start(session, task.task_id, task.revision, holder)
        assert caught.value.code == ErrorCode.system_paused
        count = await session.scalar(select(func.count()).select_from(AgentRun))
        assert count == 0
        assert paused.stop_epoch == "1"


async def test_competing_dispatchers_create_one_active_run(sessionmaker, recorded_events):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _dispatch(session, holder)
        created = await _create(session)

    async def start_once():
        async with sessionmaker() as session, session.begin():
            return await _start(session, created.task_id, created.revision, holder)

    results = await asyncio.gather(start_once(), start_once(), return_exceptions=True)
    successes = [value for value in results if not isinstance(value, BaseException)]
    failures = [value for value in results if isinstance(value, SwarmError)]
    assert len(successes) == 1
    assert len(failures) == 1 and failures[0].code == ErrorCode.stale_revision
    async with sessionmaker() as session, session.begin():
        active = await session.scalar(
            select(func.count()).select_from(AgentRun).where(AgentRun.lease_state == "active")
        )
        assert active == 1


async def test_revoke_requires_a_drain_ack_before_requeue(sessionmaker, recorded_events):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _dispatch(session, holder)
        created = await _create(session)
        started = await _start(session, created.task_id, created.revision, holder)
        await leases.heartbeat(session, started.run_token)
        assert await leases.revoke_lease(session, started.run_id) is True
        with pytest.raises(SwarmError) as heartbeat_error:
            await leases.heartbeat(session, started.run_token)
        assert heartbeat_error.value.code == ErrorCode.stale_run
        still_running = await tasks.get_task_snapshot(session, created.task_id)
        assert still_running.state == "running" and still_running.active_run_id == started.run_id
        await leases.confirm_run_stopped(
            session, started.run_id, expected_revision=still_running.revision
        )
        queued = await tasks.get_task_snapshot(session, created.task_id)
        assert queued.state == "queued" and queued.active_run_id is None


async def test_is_run_active_follows_pause_and_cancel_without_writing(sessionmaker, recorded_events):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _dispatch(session, holder)
        created = await _create(session)
        run = await _start(session, created.task_id, created.revision, holder)
        await leases.heartbeat(session, run.run_token)
        assert await leases.is_run_active(session, run.run_token) is True
        assert await leases.is_run_active(session, "not-a-token") is False
        current = await tasks.get_task_snapshot(session, created.task_id)
        revision_before = current.revision
        await leases.is_run_active(session, run.run_token)
        assert (await tasks.get_task_snapshot(session, created.task_id)).revision == revision_before  # проверка ничего не пишет
        await tasks.pause_task(session, created.task_id, expected_revision=current.revision, reason="стоп")
        assert await leases.is_run_active(session, run.run_token) is False
