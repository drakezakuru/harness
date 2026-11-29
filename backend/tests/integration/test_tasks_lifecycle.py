from __future__ import annotations

import asyncio
import hashlib
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from swarmdeck.agents.selfcheck import failure_kind_marker, kind_from_limitations
from swarmdeck.core.models.core import AgentCheckpoint, AgentRun, LeaderLease, Task
from swarmdeck.services import leases, system, tasks
from swarmdeck.testing.factories import digest
from swarmdeck.testing.hosts import ROOMY_CAPS, ROOMY_FREE, prepare_host
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg


def _started_kwargs(holder_id: uuid.UUID) -> dict[str, object]:
    return {
        "holder_id": holder_id,
        "prompt_bundle_id": uuid.uuid4(),
        "adapter_digest": digest("test-adapter"),
        "capabilities": ["children.spawn"],  # spawn требует права у самого запуска
    }


async def _prepare_dispatch(session, holder_id: uuid.UUID) -> None:
    session.add(
        LeaderLease(
            name="orchestrator",
            holder_id=holder_id,
            leader_epoch=1,
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
            revision=1,
        )
    )
    await session.flush()
    await system.set_dispatch_ready(session, expected_revision="1", ready=True)
    await prepare_host(session)


async def _create_task(session, *, created_by: uuid.UUID | None = None, role: str = "auto"):
    return await tasks.create_task(
        session,
        goal="Синтетическая задача",
        created_by=created_by or uuid.uuid4(),
        role=role,
    )


async def _start(session, task_id: str, revision: str, holder_id: uuid.UUID):
    return await leases.start_task(
        session,
        task_id,
        expected_revision=revision,
        **_started_kwargs(holder_id),
    )


async def test_create_pause_and_resume_remove_only_the_exact_hold(sessionmaker, recorded_events):
    async with sessionmaker() as session, session.begin():
        created = await _create_task(session)
        assert created.role == "researcher"
        first = await tasks.pause_task(
            session, created.task_id, expected_revision=created.revision, reason="owner pause"
        )
        second = await tasks.pause_task(
            session, created.task_id, expected_revision=first.task.revision, reason="another hold"
        )
        assert len(second.task.holds) == 2
        after_one = await tasks.resume_task(
            session,
            created.task_id,
            expected_revision=second.task.revision,
            hold_id=first.hold.hold_id,
        )
        assert after_one.state == "paused"
        assert [hold.hold_id for hold in after_one.holds] == [second.hold.hold_id]
        after_last = await tasks.resume_task(
            session,
            created.task_id,
            expected_revision=after_one.revision,
            hold_id=second.hold.hold_id,
        )
        assert after_last.state == "queued"
        assert after_last.holds == []
        assert any(event.event_type == "task.state_changed" for event in recorded_events)


async def test_two_commands_with_same_revision_have_exactly_one_winner(sessionmaker, recorded_events):
    async with sessionmaker() as session, session.begin():
        created = await _create_task(session)

    async def pause(reason: str):
        async with sessionmaker() as session, session.begin():
            return await tasks.pause_task(
                session,
                created.task_id,
                expected_revision=created.revision,
                reason=reason,
            )

    results = await asyncio.gather(pause("one"), pause("two"), return_exceptions=True)
    successes = [value for value in results if not isinstance(value, BaseException)]
    failures = [value for value in results if isinstance(value, SwarmError)]
    assert len(successes) == 1
    assert len(failures) == 1 and failures[0].code == ErrorCode.stale_revision


async def test_start_heartbeat_token_and_watchdog_revision(sessionmaker, recorded_events):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _prepare_dispatch(session, holder)
        created = await _create_task(session)
        started = await _start(session, created.task_id, created.revision, holder)
        run = await session.get(AgentRun, uuid.UUID(started.run_id))
        assert run is not None
        assert run.token_hash == "sha256:" + hashlib.sha256(started.run_token.encode()).hexdigest()
        assert started.run_token not in run.token_hash
        assert "one-time-value" not in repr(started)

        heartbeat = await leases.heartbeat(session, started.run_token)
        assert heartbeat.run_epoch == "1"
        assert heartbeat.task_revision == "2"
        snapshot = await tasks.get_task_snapshot(session, created.task_id)
        assert snapshot.state == "running"
        assert "token_hash" not in snapshot.model_dump_json()

        hung = await tasks.set_watchdog(
            session, created.task_id, expected_revision=snapshot.revision, watchdog="hung"
        )
        assert hung.revision == "3" and hung.state == "running"
        recovered = await leases.heartbeat(session, started.run_token)
        assert recovered.task_revision == "4"
        assert (await tasks.get_task_snapshot(session, created.task_id)).watchdog == "ok"


async def test_authority_unavailable_fails_closed_before_a_new_run(sessionmaker, recorded_events):
    async with sessionmaker() as session, session.begin():
        created = await _create_task(session)
        with pytest.raises(SwarmError) as caught:
            await leases.start_task(
                session,
                created.task_id,
                expected_revision=created.revision,
                **_started_kwargs(uuid.uuid4()),
            )
        assert caught.value.code == ErrorCode.authority_unavailable
        count = await session.scalar(select(func.count()).select_from(AgentRun))
        assert count == 0


async def test_stop_wait_resume_keeps_waiting_parent_behind_live_child(sessionmaker, recorded_events):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _prepare_dispatch(session, holder)
        parent = await _create_task(session)
        parent_run = await _start(session, parent.task_id, parent.revision, holder)
        await leases.heartbeat(session, parent_run.run_token)
        parent_running = await tasks.get_task_snapshot(session, parent.task_id)
        spawned = await tasks.spawn_child(
            session,
            parent.task_id,
            run_id=parent_run.run_id,
            run_token=parent_run.run_token,
            expected_revision=parent_running.revision,
            child_request_id=uuid.uuid4(),
            role="finder",
            goal="Искать синтетические данные",
        )
        child = spawned.child_task
        child_run = await _start(session, child.task_id, child.revision, holder)
        await leases.heartbeat(session, child_run.run_token)
        waiting = await tasks.wait_for_children(
            session,
            parent.task_id,
            run_id=parent_run.run_id,
            run_token=parent_run.run_token,
            expected_revision=spawned.parent_revision,
            child_task_ids=[child.task_id],
            completion_policy="all_terminal",
            checkpoint_artifact_id=uuid.uuid4(),
        )
        assert waiting.state == "waiting" and waiting.wait is not None
        wait_id = waiting.wait.wait_id
        control = await system.get_system_control(session)
        paused = await system.pause_system(
            session, expected_revision=control.revision, reason="test stop"
        )
        stopped = await tasks.get_task_snapshot(session, parent.task_id)
        assert stopped.state == "paused" and stopped.wait is not None
        assert stopped.wait.wait_id == wait_id and not stopped.wait.satisfied
        with pytest.raises(SwarmError) as stopped_heartbeat:
            await leases.heartbeat(session, child_run.run_token)
        assert stopped_heartbeat.value.code == ErrorCode.stale_run

        await system.resume_system(session, expected_revision=paused.revision)
        resumed = await tasks.get_task_snapshot(session, parent.task_id)
        child_resumed = await tasks.get_task_snapshot(session, child.task_id)
        assert resumed.state == "waiting" and resumed.wait is not None
        assert resumed.wait.wait_id == wait_id and not resumed.wait.satisfied
        assert child_resumed.state == "queued"
        with pytest.raises(SwarmError) as caught:
            await _start(session, parent.task_id, resumed.revision, holder)
        assert caught.value.code == ErrorCode.state_conflict


async def test_cancel_fences_late_finish_and_preserves_terminal(sessionmaker, recorded_events):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _prepare_dispatch(session, holder)
        created = await _create_task(session)
        started = await _start(session, created.task_id, created.revision, holder)
        await leases.heartbeat(session, started.run_token)
        running = await tasks.get_task_snapshot(session, created.task_id)
        cancelled = await tasks.cancel_task(
            session, created.task_id, expected_revision=running.revision
        )
        with pytest.raises(SwarmError) as caught:
            await tasks.finish_task(
                session,
                created.task_id,
                run_id=started.run_id,
                run_token=started.run_token,
                expected_revision=running.revision,
                outcome="completed",
                summary="late result",
            )
        assert caught.value.code == ErrorCode.stale_run
        unchanged = await tasks.get_task_snapshot(session, created.task_id)
        assert unchanged.state == "cancelled"
        assert unchanged.revision == cancelled.revision
        assert unchanged.result_outcome == "cancelled"
        with pytest.raises(SwarmError) as terminal_error:
            await tasks.pause_task(
                session,
                created.task_id,
                expected_revision=unchanged.revision,
                reason="cannot revive terminal task",
            )
        assert terminal_error.value.code == ErrorCode.state_conflict


async def test_spawn_retry_dedup_and_bounded_depth(sessionmaker, recorded_events):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _prepare_dispatch(session, holder)
        await prepare_host(session, caps=ROOMY_CAPS, metrics=ROOMY_FREE)  # 50 живых executor-ов: пул шире обычного
        current = await _create_task(session)
        for depth in range(tasks.MAX_SPAWN_DEPTH):  # глубина ограничена (решение №205: агенты порождали подзадачи рекурсивно)
            started = await _start(session, current.task_id, current.revision, holder)
            await leases.heartbeat(session, started.run_token)
            running = await tasks.get_task_snapshot(session, current.task_id)
            request_id = uuid.uuid4()
            child_result = await tasks.spawn_child(
                session,
                current.task_id,
                run_id=started.run_id,
                run_token=started.run_token,
                expected_revision=running.revision,
                child_request_id=request_id,
                role="researcher",
                goal=f"Синтетический уровень {depth + 1}",
            )
            if depth == 0:
                replay = await tasks.spawn_child(
                    session,
                    current.task_id,
                    run_id=started.run_id,
                    run_token=started.run_token,
                    expected_revision=running.revision,
                    child_request_id=request_id,
                    role="researcher",
                    goal="Синтетический уровень 1",
                )
                assert replay.child_task.task_id == child_result.child_task.task_id
                assert replay.parent_revision == child_result.parent_revision
                with pytest.raises(SwarmError) as conflict:
                    await tasks.spawn_child(
                        session,
                        current.task_id,
                        run_id=started.run_id,
                        run_token=started.run_token,
                        expected_revision=running.revision,
                        child_request_id=request_id,
                        role="researcher",
                        goal="Изменённый запрос",
                    )
                assert conflict.value.code == ErrorCode.idempotency_conflict
            current = child_result.child_task
        row = await session.get(Task, uuid.UUID(current.task_id))
        assert row is not None and row.depth == tasks.MAX_SPAWN_DEPTH
        count = await session.scalar(
            select(func.count()).select_from(Task).where(Task.child_request_id.is_not(None))
        )
        assert count == tasks.MAX_SPAWN_DEPTH
        started = await _start(session, current.task_id, current.revision, holder)
        await leases.heartbeat(session, started.run_token)
        running = await tasks.get_task_snapshot(session, current.task_id)
        with pytest.raises(SwarmError) as too_deep:
            await tasks.spawn_child(
                session, current.task_id, run_id=started.run_id, run_token=started.run_token, expected_revision=running.revision,
                child_request_id=uuid.uuid4(), role="researcher", goal="глубже нельзя",
            )
        assert too_deep.value.code == ErrorCode.forbidden


async def test_owner_wait_answer_and_retry_create_a_new_task(sessionmaker, recorded_events):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _prepare_dispatch(session, holder)
        created = await _create_task(session)
        started = await _start(session, created.task_id, created.revision, holder)
        await leases.heartbeat(session, started.run_token)
        running = await tasks.get_task_snapshot(session, created.task_id)
        choice_id = uuid.uuid4()
        waiting = await tasks.ask_owner(
            session,
            created.task_id,
            run_id=started.run_id,
            run_token=started.run_token,
            expected_revision=running.revision,
            question="Какой вариант использовать?",
            choices=[{"choice_id": str(choice_id), "label": "Вариант A"}],
            checkpoint_artifact_id=uuid.uuid4(),
        )
        assert waiting.state == "waiting" and waiting.wait is not None
        answered = await tasks.answer_owner(
            session,
            created.task_id,
            expected_revision=waiting.revision,
            question_id=waiting.wait.question_id,
            choice_id=choice_id,
        )
        assert answered.state == "queued" and answered.wait is not None and answered.wait.satisfied
        await leases.confirm_run_stopped(session, started.run_id)
        started_again = await _start(session, created.task_id, answered.revision, holder)
        await leases.heartbeat(session, started_again.run_token)
        running_again = await tasks.get_task_snapshot(session, created.task_id)
        finished = await tasks.finish_task(
            session,
            created.task_id,
            run_id=started_again.run_id,
            run_token=started_again.run_token,
            expected_revision=running_again.revision,
            outcome="partial",
            summary="Готово частично",
            limitations=["Не проверен один синтетический источник"],
        )
        assert finished.state == "done" and finished.result_outcome == "partial"
        old_row = await session.get(Task, uuid.UUID(created.task_id))
        old_revision = old_row.revision
        retried = await tasks.retry_task(
            session, created.task_id, expected_revision=finished.revision
        )
        old_after = await session.get(Task, uuid.UUID(created.task_id))
        assert retried.state == "queued" and retried.retry_of == created.task_id
        assert old_after.revision == old_revision and old_after.state == "done"


async def test_failure_kind_marker_reaches_the_task_result_for_the_autopilot(sessionmaker, recorded_events):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _prepare_dispatch(session, holder)
        created = await _create_task(session)
        started = await _start(session, created.task_id, created.revision, holder)
        await leases.heartbeat(session, started.run_token)
        running = await tasks.get_task_snapshot(session, created.task_id)
        limitations = ["квота не подтверждена цитатой", failure_kind_marker("tool")]
        await tasks.finish_task(
            session,
            created.task_id,
            run_id=started.run_id,
            run_token=started.run_token,
            expected_revision=running.revision,
            outcome="partial",
            summary="Готово частично",
            limitations=limitations,
        )
        result = await tasks.get_task_result(session, created.task_id)
        assert result is not None and list(result.limitations) == limitations
        assert kind_from_limitations(result.limitations) == "tool"


async def test_deferred_database_invariant_requires_holds_exactly_for_paused(engine):
    task_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO tasks (id, root_id, role, source, goal, created_by, state) "
                "VALUES (:id, :id, 'researcher', 'owner', 'g', :owner, 'queued')"
            ),
            {"id": task_id, "owner": uuid.uuid4()},
        )
    with pytest.raises(DBAPIError):
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE tasks SET state='paused', resume_state='queued' WHERE id=:id"),
                {"id": task_id},
            )
    hold_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE tasks SET state='paused', resume_state='queued' WHERE id=:id"),
            {"id": task_id},
        )
        await conn.execute(
            text(
                "INSERT INTO task_holds (hold_id, task_id, kind, reason) "
                "VALUES (:hold, :task, 'owner', 'test')"
            ),
            {"hold": hold_id, "task": task_id},
        )
    with pytest.raises(DBAPIError):
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM task_holds WHERE hold_id=:id"), {"id": hold_id})
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM task_holds WHERE hold_id=:id"), {"id": hold_id})
        await conn.execute(
            text("UPDATE tasks SET state='queued', resume_state=NULL WHERE id=:id"),
            {"id": task_id},
        )


async def test_system_hold_is_removed_exactly_and_owner_hold_remains(sessionmaker, recorded_events):
    async with sessionmaker() as session, session.begin():
        created = await _create_task(session)
        system_hold = await system.add_system_hold(
            session,
            created.task_id,
            expected_revision=created.revision,
            reason="barrier hold",
            stop_epoch="0",
        )
        owner_hold = await tasks.pause_task(
            session,
            created.task_id,
            expected_revision=system_hold.task.revision,
            reason="owner hold",
        )
        after_system_remove = await system.remove_system_hold(
            session,
            created.task_id,
            expected_revision=owner_hold.task.revision,
            hold_id=system_hold.hold.hold_id,
            stop_epoch="0",
        )
        assert after_system_remove.state == "paused"
        assert [hold.hold_id for hold in after_system_remove.holds] == [owner_hold.hold.hold_id]
        resumed = await tasks.resume_task(
            session,
            created.task_id,
            expected_revision=after_system_remove.revision,
            hold_id=owner_hold.hold.hold_id,
        )
        assert resumed.state == "queued" and resumed.holds == []


async def test_terminal_children_satisfy_wait_immediately_with_event(sessionmaker, recorded_events):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _prepare_dispatch(session, holder)
        parent = await _create_task(session)
        parent_run = await _start(session, parent.task_id, parent.revision, holder)
        await leases.heartbeat(session, parent_run.run_token)
        parent_running = await tasks.get_task_snapshot(session, parent.task_id)
        spawned = await tasks.spawn_child(
            session,
            parent.task_id,
            run_id=parent_run.run_id,
            run_token=parent_run.run_token,
            expected_revision=parent_running.revision,
            child_request_id=uuid.uuid4(),
            role="researcher",
            goal="Синтетический ребёнок",
        )
        child_run = await _start(session, spawned.child_task.task_id, spawned.child_task.revision, holder)
        await leases.heartbeat(session, child_run.run_token)
        child_running = await tasks.get_task_snapshot(session, spawned.child_task.task_id)
        await tasks.finish_task(
            session,
            spawned.child_task.task_id,
            run_id=child_run.run_id,
            run_token=child_run.run_token,
            expected_revision=child_running.revision,
            outcome="failed",
            summary="Синтетический сбой",
            reason="Нет тестовых данных",
        )
        queued = await tasks.wait_for_children(
            session,
            parent.task_id,
            run_id=parent_run.run_id,
            run_token=parent_run.run_token,
            expected_revision=spawned.parent_revision,
            child_task_ids=[spawned.child_task.task_id],
            checkpoint_artifact_id=uuid.uuid4(),
        )
        assert queued.state == "queued" and queued.wait is not None and queued.wait.satisfied
        assert any(
            event.event_type == "task.wait_satisfied" and event.task_id == uuid.UUID(parent.task_id)
            for event in recorded_events
        )


async def test_cancel_subtree_cancels_descendants_in_one_transaction(sessionmaker, recorded_events):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _prepare_dispatch(session, holder)
        parent = await _create_task(session)
        parent_run = await _start(session, parent.task_id, parent.revision, holder)
        await leases.heartbeat(session, parent_run.run_token)
        parent_running = await tasks.get_task_snapshot(session, parent.task_id)
        child_result = await tasks.spawn_child(
            session,
            parent.task_id,
            run_id=parent_run.run_id,
            run_token=parent_run.run_token,
            expected_revision=parent_running.revision,
            child_request_id=uuid.uuid4(),
            role="researcher",
            goal="Первый уровень",
        )
        child_run = await _start(session, child_result.child_task.task_id, child_result.child_task.revision, holder)
        await leases.heartbeat(session, child_run.run_token)
        child_running = await tasks.get_task_snapshot(session, child_result.child_task.task_id)
        grandchild = await tasks.spawn_child(
            session,
            child_result.child_task.task_id,
            run_id=child_run.run_id,
            run_token=child_run.run_token,
            expected_revision=child_running.revision,
            child_request_id=uuid.uuid4(),
            role="finder",
            goal="Второй уровень",
        )
        assert grandchild.child_task.parent_task_id == child_result.child_task.task_id
        cancelled = await tasks.cancel_task(
            session,
            parent.task_id,
            expected_revision=child_result.parent_revision,
            subtree=True,
        )
        assert cancelled.state == "cancelled"
        states = (
            await session.scalars(
                select(Task.state).where(Task.root_id == uuid.UUID(parent.task_id))
            )
        ).all()
        assert states and set(states) == {"cancelled"}


async def test_wait_children_rejects_a_foreign_task(sessionmaker, recorded_events):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        await _prepare_dispatch(session, holder)
        parent = await _create_task(session)
        foreign = await _create_task(session)
        parent_run = await _start(session, parent.task_id, parent.revision, holder)
        await leases.heartbeat(session, parent_run.run_token)
        running = await tasks.get_task_snapshot(session, parent.task_id)
        with pytest.raises(SwarmError) as caught:
            await tasks.wait_for_children(
                session,
                parent.task_id,
                run_id=parent_run.run_id,
                run_token=parent_run.run_token,
                expected_revision=running.revision,
                child_task_ids=[foreign.task_id],
                checkpoint_artifact_id=uuid.uuid4(),
            )
        assert caught.value.code == ErrorCode.forbidden
        unchanged = await tasks.get_task_snapshot(session, parent.task_id)
        assert unchanged.state == "running" and unchanged.wait is None
        count = await session.scalar(select(func.count()).select_from(AgentCheckpoint))
        assert count == 0
