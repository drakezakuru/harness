"""Снятие карантина после восстановления: решение владельца, при сверенных операциях и готовой сети."""

import uuid

import pytest
from sqlalchemy import text

from swarmdeck.core.db import transaction
from swarmdeck.services import stop, system
from swarmdeck.testing.factories import make_operation
from swarmdeck.testing.hosts import prepare_host
from swarmdeck.wire.c16_backup import RESTORE_REASON
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def quarantine(sessionmaker, *, ready=True):
    restore_id = uuid.uuid4()
    async with transaction(sessionmaker) as session:
        if ready:
            await prepare_host(session)
            control = await system.get_system_control(session)
            await system.set_dispatch_ready(session, expected_revision=control.revision, ready=True)
        await session.execute(
            text("UPDATE system_control SET paused = true, pause_reason = :r, restore_id = :id, revision = revision + 1"),
            {"r": RESTORE_REASON, "id": restore_id},
        )
    return restore_id


async def revision(sessionmaker):
    async with transaction(sessionmaker) as session:
        return (await system.get_system_control(session)).revision


async def attempt(sessionmaker, restore_id, expected=None):
    async with transaction(sessionmaker) as session:
        return await stop.resume_restore(session, restore_id=restore_id, expected_revision=expected or await _rev(session))


async def _rev(session):
    return (await system.get_system_control(session)).revision


async def test_resume_lifts_the_quarantine_and_the_pause_when_everything_is_settled(sessionmaker):
    restore_id = await quarantine(sessionmaker)
    snapshot = await attempt(sessionmaker, restore_id)
    assert snapshot.paused is False and snapshot.holds == []


async def test_wrong_restore_id_stale_revision_and_missing_restore_are_refused(sessionmaker):
    restore_id = await quarantine(sessionmaker)
    with pytest.raises(SwarmError) as wrong:
        await attempt(sessionmaker, uuid.uuid4())
    assert wrong.value.code is ErrorCode.not_found
    with pytest.raises(SwarmError) as stale:
        await attempt(sessionmaker, restore_id, expected="999")
    assert stale.value.code is ErrorCode.stale_revision
    await attempt(sessionmaker, restore_id)
    with pytest.raises(SwarmError) as again:
        await attempt(sessionmaker, restore_id)
    assert again.value.code is ErrorCode.not_found  # карантина уже нет


async def test_unreconciled_operations_block_the_resume_without_replaying_them(sessionmaker):
    restore_id = await quarantine(sessionmaker)
    async with sessionmaker() as session:
        conn = await session.connection()
        await make_operation(conn, state="unknown")
        await session.commit()
    with pytest.raises(SwarmError) as blocked:
        await attempt(sessionmaker, restore_id)
    assert blocked.value.code is ErrorCode.state_conflict


async def test_resume_needs_a_valid_network_readiness(sessionmaker):
    restore_id = await quarantine(sessionmaker, ready=False)
    with pytest.raises(SwarmError) as refused:
        await attempt(sessionmaker, restore_id)
    assert refused.value.code is ErrorCode.network_not_ready


async def test_a_separate_stop_pause_survives_the_restore_resume(sessionmaker):
    restore_id = await quarantine(sessionmaker)
    async with transaction(sessionmaker) as session:
        await session.execute(text("UPDATE system_control SET pause_reason = 'СТОП владельца'"))
    snapshot = await attempt(sessionmaker, restore_id)
    assert snapshot.paused is True and [h.kind.value for h in snapshot.holds] == ["system"]


async def test_resume_releases_the_restore_holds_of_unfinished_tasks_but_keeps_other_holds(sessionmaker, owner_sessionmaker):
    from swarmdeck.services import tasks

    async with transaction(sessionmaker) as session:
        queued = (await tasks.create_task(session, goal="Ждёт в очереди", created_by=uuid.uuid4())).task_id
        held = (await tasks.create_task(session, goal="Ещё и пауза владельца", created_by=uuid.uuid4())).task_id
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, held)
        await tasks.pause_task(session, held, expected_revision=snap.revision, reason="пауза владельца")
    restore_id = await quarantine(sessionmaker)
    async with transaction(owner_sessionmaker) as session:  # как делает ops/restore.py: hold `restore` + пауза у каждой нетерминальной задачи
        await session.execute(text("INSERT INTO task_holds (hold_id, task_id, kind, reason) SELECT gen_random_uuid(), id, 'restore', 'восстановление' FROM tasks"))
        await session.execute(text("UPDATE tasks SET resume_state = COALESCE(resume_state, 'queued'), state = 'paused', revision = revision + 1 WHERE state = 'queued'"))
    await attempt(sessionmaker, restore_id)
    async with transaction(sessionmaker) as session:
        assert (await tasks.get_task_snapshot(session, queued)).state.value == "queued"  # карантин снят — задача вернулась в очередь
        still = await tasks.get_task_snapshot(session, held)
    assert still.state.value == "paused" and [h.kind.value for h in still.holds] == ["owner"]  # пауза владельца сохранена
