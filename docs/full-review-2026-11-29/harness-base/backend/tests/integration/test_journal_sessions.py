from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError

from swarmdeck.db.roles import RETENTION
from swarmdeck.services import approvals, journal, rollback
from swarmdeck.testing.factories import make_operation, make_run, make_task
from swarmdeck.wire.c21_rollback import RollbackCaptureDTO
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg


async def _seed_task_run(owner_engine, *, parent_id=None, root_id=None, role="researcher"):
    async with owner_engine.begin() as conn:
        task_values = {"role": role, "source": "spawn" if parent_id else "owner"}
        if parent_id is not None:
            task_values.update(parent_id=parent_id, root_id=root_id)
        task_id = await make_task(conn, **task_values)
        run_id = await make_run(conn, task_id)
    return task_id, run_id


async def _create_session(sessionmaker, task_id, run_id, *, parent_session_id=None):
    async with sessionmaker.begin() as session:
        result = await journal.create_session_run(
            session,
            task_id=task_id,
            run_id=run_id,
            parent_session_id=parent_session_id,
        )
    return result


async def _terminalize_task_run(owner_engine, task_id, run_id):
    async with owner_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE tasks SET state='done', result_outcome='completed', "
                "revision=revision+1, updated_at=now() WHERE id=:task_id"
            ),
            {"task_id": task_id},
        )
        await conn.execute(
            text(
                "UPDATE agent_runs SET status='finished', lease_state='expired', "
                "finished_at=now() WHERE run_id=:run_id"
            ),
            {"run_id": run_id},
        )


async def test_j20_own_run_only_redacts_before_write_and_export_requires_approval(
    owner_engine, sessionmaker, recorded_events
):
    task_id, run_id = await _seed_task_run(owner_engine)
    foreign_task_id, foreign_run_id = await _seed_task_run(owner_engine)
    own = await _create_session(sessionmaker, task_id, run_id)
    foreign = await _create_session(sessionmaker, foreign_task_id, foreign_run_id)
    session_id = uuid.UUID(own.session_id)
    fake_secret = "xoxb" + "-1234567890-FAKEFAKEFAKE"
    owner_id = uuid.uuid4()

    async with sessionmaker.begin() as session:
        for rejected in (
            {"summary": fake_secret},
            {"summary": "safe", "payload": fake_secret},
        ):
            with pytest.raises(SwarmError) as caught:
                await journal.append_entry(
                    session,
                    session_id,
                    kind="llm_response",
                    summary=rejected["summary"],
                    correlation_id=uuid.uuid4(),
                    actor_run_id=uuid.UUID(own.run_id),
                    payload=rejected.get("payload"),
                )
            assert caught.value.code == ErrorCode.validation_error
        with pytest.raises(SwarmError) as capability:
            await journal.list_entries(
                session,
                session_id,
                principal_kind="run",
                principal_run_id=uuid.UUID(own.run_id),
                capabilities=(),
            )
        assert capability.value.code == ErrorCode.forbidden
        entry = await journal.append_entry(
            session,
            session_id,
            kind="llm_response",
            summary="токен вырезан",
            correlation_id=uuid.uuid4(),
            actor_run_id=uuid.UUID(own.run_id),
            payload_artifact_id=uuid.uuid4(),
            payload_digest="sha256:" + "b" * 64,
            payload_bytes=64,
            payload_truncated=True,
            redaction_state="partial",
        )
        assert entry.seq == "1" and entry.classification == "secret_redacted"
        with pytest.raises(SwarmError) as caught:
            await journal.list_entries(
                session,
                session_id,
                principal_kind="run",
                principal_run_id=uuid.UUID(foreign.run_id),
                capabilities={"journal.read"},
            )
        assert caught.value.code == ErrorCode.not_found
        with pytest.raises(SwarmError) as missing:
            await journal.list_entries(
                session,
                uuid.uuid4(),
                principal_kind="run",
                principal_run_id=uuid.UUID(foreign.run_id),
                capabilities={"journal.read"},
            )
        assert missing.value.code == caught.value.code
        with pytest.raises(SwarmError) as approval:
            await journal.export_session(
                session,
                session_id,
                owner_id=owner_id,
                approval_id=None,
                operation_id=uuid.uuid4(),
            )
        assert approval.value.code == ErrorCode.approval_required
        stale_target = journal.journal_export_approval_target(session_id, 1)
        stale_approval = await approvals.create_approval(
            session, owner_id=owner_id, target=stale_target, approved=True
        )
        next_entry = await journal.append_entry(
            session,
            session_id,
            kind="tool_call",
            summary="следующая запись",
            correlation_id=uuid.uuid4(),
            actor_run_id=uuid.UUID(own.run_id),
        )
        assert next_entry.seq == "2"
        with pytest.raises(SwarmError) as stale:
            await journal.export_session(
                session,
                session_id,
                owner_id=owner_id,
                approval_id=stale_approval.approval_id,
                operation_id=uuid.uuid4(),
            )
        assert stale.value.code == ErrorCode.approval_required
        assert stale_approval.status == "approved"

        export_target = journal.journal_export_approval_target(session_id, 2)
        export_approval = await approvals.create_approval(
            session, owner_id=owner_id, target=export_target, approved=True
        )
        exported = await journal.export_session(
            session,
            session_id,
            owner_id=owner_id,
            approval_id=export_approval.approval_id,
            operation_id=uuid.uuid4(),
        )
        owned = await journal.list_entries(
            session,
            session_id,
            principal_kind="run",
            principal_run_id=uuid.UUID(own.run_id),
            capabilities={"journal.read"},
        )
        page = await journal.list_entries(
            session,
            session_id,
            after_seq=0,
            limit=1,
            principal_kind="run",
            principal_run_id=uuid.UUID(own.run_id),
            capabilities={"journal.read"},
        )

    export_text = exported.model_dump_json()
    assert fake_secret not in export_text
    assert "payload_content" not in export_text
    assert fake_secret not in owned.model_dump_json()
    assert [item.seq for item in owned.entries] == ["1", "2"]
    assert owned.entries[0].summary == "токен вырезан"
    assert owned.entries[0].payload_truncated is True
    assert (page.session.first_seq, page.session.last_seq) == ("1", "2")
    assert page.next_after_seq == "1" and page.entries[0].seq == "1"
    assert "journal.entry_appended" in [item.event_type for item in recorded_events]


async def test_root_and_child_sessions_are_listed_by_task_and_crash_stays_open(
    owner_engine, sessionmaker, recorded_events
):
    root_task, root_run = await _seed_task_run(owner_engine, role="coder")
    child_task, child_run = await _seed_task_run(
        owner_engine, parent_id=root_task, root_id=root_task, role="finder"
    )
    root_session = await _create_session(sessionmaker, root_task, root_run)
    child_session = await _create_session(
        sessionmaker,
        child_task,
        child_run,
        parent_session_id=uuid.UUID(root_session.session_id),
    )
    async with owner_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE agent_runs SET status='failed', lease_state='expired', "
                "finished_at=now() WHERE run_id=:run_id"
            ),
            {"run_id": child_run},
        )
    async with sessionmaker() as session:
        all_sessions = await journal.list_sessions_by_task(session, root_task)
        child_only = await journal.list_sessions_by_task(session, child_task)
        incomplete = await journal.list_incomplete_sessions(session, task_id=root_task)
    assert {item.session_id for item in all_sessions} == {
        root_session.session_id,
        child_session.session_id,
    }
    assert [item.session_id for item in child_only] == [child_session.session_id]
    assert all(item.outcome is None and item.finished_at is None for item in incomplete)
    crashed = next(item for item in incomplete if item.run_id == str(child_run))
    assert crashed.session_id == child_session.session_id
    assert len([item for item in recorded_events if item.event_type == "journal.session_started"]) == 2


async def test_c02_result_finishes_session_and_retention_blockers_clear(
    owner_engine, sessionmaker, recorded_events
):
    task_id, run_id = await _seed_task_run(owner_engine)
    created = await _create_session(sessionmaker, task_id, run_id)
    async with owner_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE tasks SET state='done', result_outcome='completed', "
                "revision=revision+1, updated_at=now() WHERE id=:task_id"
            ),
            {"task_id": task_id},
        )
        await conn.execute(
            text(
                "UPDATE agent_runs SET status='finished', lease_state='expired', "
                "finished_at=now() WHERE run_id=:run_id"
            ),
            {"run_id": run_id},
        )
    async with sessionmaker.begin() as session:
        finished = await journal.finish_session_from_task(session, uuid.UUID(created.session_id))
        blockers = await journal.retention_blockers(session, uuid.UUID(created.session_id))
    assert finished.outcome == "completed" and finished.finished_at is not None
    assert finished.retention_class == "standard" and blockers == ()
    assert "journal.session_finished" in [item.event_type for item in recorded_events]


async def test_retention_blocks_active_children_unknown_operations_and_rollback_points(
    owner_engine, sessionmaker, pg_db, recorded_events
):
    active_task, active_run = await _seed_task_run(owner_engine)
    child_task, child_run = await _seed_task_run(
        owner_engine, parent_id=active_task, root_id=active_task, role="finder"
    )
    active_session = await _create_session(sessionmaker, active_task, active_run)
    await _create_session(
        sessionmaker,
        child_task,
        child_run,
        parent_session_id=uuid.UUID(active_session.session_id),
    )
    await _terminalize_task_run(owner_engine, active_task, active_run)
    async with sessionmaker.begin() as session:
        active_finished = await journal.finish_session_from_task(
            session, uuid.UUID(active_session.session_id)
        )
        active_blockers = await journal.retention_blockers(
            session, uuid.UUID(active_session.session_id)
        )
    assert active_finished.retention_class == "pinned"
    assert active_blockers == ("active_child_session",)

    operation_task, operation_run = await _seed_task_run(owner_engine)
    operation_session = await _create_session(sessionmaker, operation_task, operation_run)
    async with owner_engine.begin() as conn:
        await make_operation(
            conn, task_id=operation_task, safety="nonrepeatable", state="unknown"
        )
    await _terminalize_task_run(owner_engine, operation_task, operation_run)
    async with sessionmaker.begin() as session:
        operation_finished = await journal.finish_session_from_task(
            session, uuid.UUID(operation_session.session_id)
        )
        operation_blockers = await journal.retention_blockers(
            session, uuid.UUID(operation_session.session_id)
        )
    assert operation_finished.retention_class == "pinned"
    assert operation_blockers == ("unresolved_operation",)

    point_task, point_run = await _seed_task_run(owner_engine)
    point_session = await _create_session(sessionmaker, point_task, point_run)
    point_request = RollbackCaptureDTO(
        scope="task",
        reason="retention check",
        trigger="pre_config",
        task_id=str(point_task),
        run_id=None,
        release_id=None,
        consistency_epoch="1",
        expected_revision="1",
        domains=["config"],
    )
    async with sessionmaker.begin() as session:
        point = await rollback.capture_rollback_point(session, point_request)
    assert point.state == "ready"
    await _terminalize_task_run(owner_engine, point_task, point_run)
    async with sessionmaker.begin() as session:
        point_finished = await journal.finish_session_from_task(
            session, uuid.UUID(point_session.session_id)
        )
        point_blockers = await journal.retention_blockers(
            session, uuid.UUID(point_session.session_id)
        )
    assert point_finished.retention_class == "pinned"
    assert point_blockers == ("rollback_point",)

    session_ids = [
        uuid.UUID(active_session.session_id),
        uuid.UUID(operation_session.session_id),
        uuid.UUID(point_session.session_id),
    ]
    async with owner_engine.begin() as conn:
        for session_id in session_ids:
            await conn.execute(
                text("UPDATE session_runs SET retention_class='standard' WHERE session_id=:id"),
                {"id": session_id},
            )
    retention_engine = pg_db.engine(role=RETENTION)
    try:
        for session_id in session_ids:
            async with retention_engine.begin() as conn:
                blocked = await conn.scalar(
                    text("SELECT public.swarmdeck_session_retention_blocked(:id)"),
                    {"id": session_id},
                )
                assert blocked is True
                deleted = await conn.scalar(
                    text("DELETE FROM session_runs WHERE session_id=:id RETURNING session_id"),
                    {"id": session_id},
                )
                assert deleted is None
                retained = await conn.scalar(
                    text("SELECT session_id FROM session_runs WHERE session_id=:id"),
                    {"id": session_id},
                )
                assert retained == session_id
    finally:
        await retention_engine.dispose()


async def test_concurrent_append_seq_follows_lock_and_commit_order(
    owner_engine, engine, sessionmaker, recorded_events
):
    task_id, run_id = await _seed_task_run(owner_engine)
    created = await _create_session(sessionmaker, task_id, run_id)
    session_id = uuid.UUID(created.session_id)
    lock_wait_started = asyncio.Event()

    def observe_lock(connection, _cursor, statement, _parameters, _context, _many):
        if connection.info.get("journal_lock_probe") and "FOR UPDATE" in statement.upper():
            lock_wait_started.set()

    event.listen(engine.sync_engine, "before_cursor_execute", observe_lock)
    try:
        async with sessionmaker() as first:
            await first.begin()
            first_entry = await journal.append_entry(
                first,
                session_id,
                kind="tool_call",
                summary="первая транзакция",
                correlation_id=uuid.uuid4(),
                actor_run_id=run_id,
            )

            async def second_writer():
                async with sessionmaker() as second:
                    async with second.begin():
                        connection = await second.connection()
                        connection.sync_connection.info["journal_lock_probe"] = True
                        return await journal.append_entry(
                            second,
                            session_id,
                            kind="tool_result",
                            summary="вторая транзакция",
                            correlation_id=uuid.uuid4(),
                            actor_run_id=run_id,
                        )

            pending = asyncio.create_task(second_writer())
            await asyncio.wait_for(lock_wait_started.wait(), timeout=10)
            await first.commit()
            second_entry = await asyncio.wait_for(pending, timeout=10)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", observe_lock)

    async with sessionmaker() as session:
        page = await journal.list_entries(session, session_id, after_seq=0, limit=200)
    assert (first_entry.seq, second_entry.seq) == ("1", "2")
    assert [item.seq for item in page.entries] == ["1", "2"]
    assert [item.event_type for item in recorded_events].count("journal.entry_appended") == 2


async def test_runtime_and_trigger_block_journal_mutation(
    owner_engine, sessionmaker, recorded_events
):
    task_id, run_id = await _seed_task_run(owner_engine)
    created = await _create_session(sessionmaker, task_id, run_id)
    async with sessionmaker.begin() as session:
        entry = await journal.append_entry(
            session,
            uuid.UUID(created.session_id),
            kind="checkpoint",
            summary="immutable",
            correlation_id=uuid.uuid4(),
            actor_run_id=run_id,
        )
    statements = (
        ("UPDATE journal_entries SET summary='changed' WHERE entry_id=:entry_id", {"entry_id": entry.entry_id}),
        ("DELETE FROM journal_entries WHERE entry_id=:entry_id", {"entry_id": entry.entry_id}),
        ("TRUNCATE TABLE journal_entries", {}),
    )
    for statement, params in statements:
        with pytest.raises(DBAPIError):
            async with sessionmaker.begin() as session:
                await session.execute(text(statement), params)
        with pytest.raises(DBAPIError):
            async with owner_engine.begin() as connection:
                await connection.execute(text(statement), params)
