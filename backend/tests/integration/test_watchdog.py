"""Watchdog и провал задачи оркестратором (T15/T16/T18) на PostgreSQL."""

import asyncio
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import text

from swarmdeck.core.db import transaction
from swarmdeck.services import leases, resources, tasks, watchdog
from swarmdeck.testing.runs import start_run, task_revision
from swarmdeck.wire.c12_resource import ResourceLeaseState as S
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def age_run(owner_sessionmaker, run_id, *, heartbeat=None, issued=None, keep_lease=True):
    """Состарить run: последний heartbeat и/или момент выдачи — на столько минут назад."""
    sets, params = [], {"id": uuid.UUID(run_id)}
    if heartbeat is not None:
        sets.append("last_heartbeat_at = now() - make_interval(mins => :hb)")
        params["hb"] = heartbeat
    if issued is not None:
        sets.append("issued_at = now() - make_interval(mins => :iss)")
        params["iss"] = issued
    if keep_lease:
        sets.append("expires_at = now() + interval '1 hour'")  # lease жив: проверяем именно наблюдение, а не его истечение
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text(f"UPDATE agent_runs SET {', '.join(sets)} WHERE run_id = :id"), params)


async def snapshot_of(sessionmaker, task_id):
    async with transaction(sessionmaker) as session:
        return await tasks.get_task_snapshot(session, task_id)


async def refused(code, awaitable):
    with pytest.raises(SwarmError) as caught:
        await awaitable
    assert caught.value.code is code, caught.value


async def test_a_silent_run_is_marked_hung_once_and_the_task_keeps_its_state(sessionmaker, owner_sessionmaker, recorded_events):
    run = await start_run(sessionmaker)
    await age_run(owner_sessionmaker, run.run_id, heartbeat=11)
    recorded_events.clear()

    report = await watchdog.scan(sessionmaker)
    assert report.hung == [run.task_id] and report.timed_out == []
    snap = await snapshot_of(sessionmaker, run.task_id)
    assert snap.state.value == "running" and snap.watchdog.value == "hung" and snap.active_run_id == run.run_id
    assert [e.event_type for e in recorded_events] == ["task.watchdog_changed"]

    recorded_events.clear()
    again = await watchdog.scan(sessionmaker)
    assert again.hung == [] and again.skipped == 0 and recorded_events == []  # метка и алерт — один раз


async def test_a_recent_heartbeat_is_not_hung_and_the_threshold_is_configurable(sessionmaker, owner_sessionmaker):
    run = await start_run(sessionmaker)
    await age_run(owner_sessionmaker, run.run_id, heartbeat=9)
    assert (await watchdog.scan(sessionmaker)).hung == []
    assert (await watchdog.scan(sessionmaker, hang_timeout=timedelta(minutes=5))).hung == [run.task_id]


async def test_a_run_that_never_sent_a_heartbeat_is_judged_from_its_issue_time(sessionmaker, owner_sessionmaker):
    run = await start_run(sessionmaker, first_heartbeat=False)
    assert (await snapshot_of(sessionmaker, run.task_id)).state.value == "starting"
    assert (await watchdog.scan(sessionmaker)).hung == []
    await age_run(owner_sessionmaker, run.run_id, issued=11)
    assert (await watchdog.scan(sessionmaker)).hung == [run.task_id]


async def test_a_returning_heartbeat_clears_the_mark_without_changing_the_state(sessionmaker, owner_sessionmaker):
    run = await start_run(sessionmaker)
    await age_run(owner_sessionmaker, run.run_id, heartbeat=11)
    await watchdog.scan(sessionmaker)
    async with transaction(sessionmaker) as session:
        await leases.heartbeat(session, run.run_token)
    snap = await snapshot_of(sessionmaker, run.task_id)
    assert snap.watchdog.value == "ok" and snap.state.value == "running"
    assert (await watchdog.scan(sessionmaker)).hung == []  # свежий heartbeat — повода нет


async def test_the_timeout_fails_the_task_and_starts_the_release_of_its_resources(sessionmaker, owner_sessionmaker):
    run = await start_run(sessionmaker)
    await age_run(owner_sessionmaker, run.run_id, issued=121)

    report = await watchdog.scan(sessionmaker)
    assert report.timed_out == [run.task_id] and report.hung == []  # таймаут главнее наблюдения
    snap = await snapshot_of(sessionmaker, run.task_id)
    assert snap.state.value == "failed" and snap.result_outcome.value == "failed" and snap.active_run_id is None
    async with transaction(sessionmaker) as session:
        result = await tasks.get_task_result(session, run.task_id)
        states = [item.state for item in await resources.list_leases(session, run_id=run.run_id)]
        await refused(ErrorCode.stale_run, leases.heartbeat(session, run.run_token))  # старый run отозван
    assert result.reason == watchdog.TIMEOUT_REASON
    assert states == [S.releasing]  # ресурс не освобождён, пока процесс не подтверждён исчезнувшим

    async with transaction(owner_sessionmaker) as session:
        status = (await session.execute(text("SELECT status, lease_state FROM agent_runs WHERE run_id = :r"), {"r": uuid.UUID(run.run_id)})).one()
    assert tuple(status) == ("stopping", "revoked")
    assert (await watchdog.scan(sessionmaker)).timed_out == []  # терминальное не трогаем


async def test_paused_and_terminal_tasks_are_never_flagged_or_failed(sessionmaker, owner_sessionmaker):
    paused = await start_run(sessionmaker)
    async with transaction(sessionmaker) as session:
        await tasks.pause_task(
            session, paused.task_id, expected_revision=await task_revision(sessionmaker, paused.task_id), reason="пауза"
        )
    await age_run(owner_sessionmaker, paused.run_id, heartbeat=500, issued=500)

    done = await start_run(sessionmaker, holder_id=paused.holder_id, prepare_dispatch=False)
    async with transaction(sessionmaker) as session:
        await tasks.finish_task(
            session, done.task_id, run_id=done.run_id, run_token=done.run_token,
            expected_revision=await task_revision(sessionmaker, done.task_id), outcome="completed", summary="готово",
        )
    await age_run(owner_sessionmaker, done.run_id, heartbeat=500, issued=500)

    report = await watchdog.scan(sessionmaker)
    assert (report.hung, report.timed_out, report.skipped) == ([], [], 0)
    assert (await snapshot_of(sessionmaker, paused.task_id)).state.value == "paused"


async def test_two_scans_at_once_fail_the_task_only_once(sessionmaker, owner_sessionmaker, recorded_events):
    run = await start_run(sessionmaker)
    await age_run(owner_sessionmaker, run.run_id, issued=500)
    recorded_events.clear()
    reports = await asyncio.gather(*(watchdog.scan(sessionmaker) for _ in range(3)))
    assert sum(len(r.timed_out) for r in reports) == 1
    assert [e.event_type for e in recorded_events].count("task.finished") == 1  # один терминальный исход, один алерт
    assert (await snapshot_of(sessionmaker, run.task_id)).state.value == "failed"


async def test_fail_task_validates_and_never_overwrites_a_terminal_result(sessionmaker):
    run = await start_run(sessionmaker)
    revision = await task_revision(sessionmaker, run.task_id)
    for bad in ("", "   ", "ключ sk-" + "a" * 30):
        async with transaction(sessionmaker) as session:
            await refused(ErrorCode.validation_error, tasks.fail_task(session, run.task_id, expected_revision=revision, reason=bad))
    async with transaction(sessionmaker) as session:
        await refused(ErrorCode.stale_revision, tasks.fail_task(session, run.task_id, expected_revision="999", reason="сбой"))
    async with transaction(sessionmaker) as session:
        failed = await tasks.fail_task(session, run.task_id, expected_revision=revision, reason="oom")
    assert failed.state.value == "failed"
    async with transaction(sessionmaker) as session:
        await refused(
            ErrorCode.state_conflict,
            tasks.fail_task(session, run.task_id, expected_revision=failed.revision, reason="повторно"),
        )
        result = await tasks.get_task_result(session, run.task_id)
    assert result.reason == "oom"  # первая причина не затёрта


async def test_a_queued_task_cannot_be_failed_by_the_watchdog_path(sessionmaker):
    async with transaction(sessionmaker) as session:
        created = await tasks.create_task(session, goal="ещё не запущена", created_by=uuid.uuid4())
    async with transaction(sessionmaker) as session:
        await refused(ErrorCode.state_conflict, tasks.fail_task(session, created.task_id, expected_revision=created.revision, reason="сбой"))


async def test_a_heartbeat_that_arrives_after_candidate_selection_cancels_the_hung_mark(sessionmaker, owner_sessionmaker):
    run = await start_run(sessionmaker)
    await age_run(owner_sessionmaker, run.run_id, heartbeat=11)
    async with transaction(sessionmaker) as session:
        (candidate,) = await watchdog.find_hung(session)
    async with transaction(sessionmaker) as session:  # пульс вернулся между выбором и записью: ревизия задачи при этом не меняется
        await leases.heartbeat(session, run.run_token)
    assert await watchdog.mark_hung(sessionmaker, candidate) is False
    assert (await snapshot_of(sessionmaker, run.task_id)).watchdog.value == "ok"

    await age_run(owner_sessionmaker, run.run_id, heartbeat=11)  # молчит снова — метка ставится
    async with transaction(sessionmaker) as session:
        (again,) = await watchdog.find_hung(session)
    assert await watchdog.mark_hung(sessionmaker, again) is True
