"""ORCH-04: «Запустить сейчас» (вытеснение) и алерт о голодании очереди — на PostgreSQL, с подставными участниками."""

import uuid
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import text
from test_orchestrator import FakeActuator, FakePlanner, boot, enqueue, leader, refused, task_state

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.services import leases, orchestrator, preemption, resources, system, tasks
from swarmdeck.testing.hosts import CAPS, EXECUTOR
from swarmdeck.wire.errors import ErrorCode

pytestmark = pytest.mark.pg

ONE_EXECUTOR = {**CAPS, "ram_bytes": EXECUTOR["ram_bytes"]}


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def run_one(sessionmaker, lead, *, checkpoint=True):
    """Запускает голову очереди и (по умолчанию) записывает чекпоинт; возвращает запуск."""
    report = await orchestrator.dispatch_cycle(sessionmaker, lead, FakePlanner(), FakeActuator(sessionmaker))
    (run,) = report.started
    if checkpoint:
        async with transaction(sessionmaker) as session:
            snap = await tasks.get_task_snapshot(session, run.task_id)
            await leases.record_checkpoint(session, run_id=run.run_id, run_token=run.run_token, expected_revision=snap.revision)
    return run


async def request(sessionmaker, task_id):
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, task_id)
        return await preemption.request_run_now(session, task_id, expected_revision=snap.revision)


async def confirm_release(sessionmaker, run_id):
    async with transaction(sessionmaker) as session:
        for lease in await resources.list_leases(session, run_id=run_id):
            await resources.confirm_released(session, lease.resource_lease_id, ack_id=uuid.uuid4(), absence_confirmed=True)


async def test_run_now_pauses_the_lowest_priority_running_task_and_starts_the_marked_one_after_ack(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker, caps=ONE_EXECUTOR)
    _, lead = await leader(sessionmaker)
    victim, waiting, other = await enqueue(sessionmaker, owner_sessionmaker, (1, 30), (1, 10), (5, 5))
    async with transaction(owner_sessionmaker) as session:  # `other` ставим ниже всех: первым запустится самый старый
        await session.execute(text("UPDATE tasks SET priority = 0 WHERE id = :id"), {"id": uuid.UUID(other)})
    run = await run_one(sessionmaker, lead)
    assert await task_state(sessionmaker, run.task_id) == "running"
    running_id = run.task_id
    target = waiting if running_id != waiting else victim

    marked = await request(sessionmaker, target)
    assert marked.state.value == "queued"
    report = await orchestrator.dispatch_cycle(sessionmaker, lead, FakePlanner(), FakeActuator(sessionmaker))
    assert report.preempted == [(running_id, target)] and report.started == []
    assert await task_state(sessionmaker, running_id) == "paused"
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, running_id)
    assert [h.kind.value for h in snap.holds] == ["preempt"] and snap.holds[0].reason == f"owner_preempt:{target}"

    again = await orchestrator.dispatch_cycle(sessionmaker, lead, FakePlanner(), FakeActuator(sessionmaker))
    assert again.preempted == [] and again.started == []  # одна жертва на задачу; ресурс ещё не подтверждён

    await confirm_release(sessionmaker, run.run_id)
    launched = FakeActuator(sessionmaker)
    final = await orchestrator.dispatch_cycle(sessionmaker, lead, FakePlanner(), launched)
    assert launched.launched == [target]  # метка ставит задачу впереди остальных
    assert await task_state(sessionmaker, target) == "running"

    cycle = await preemption.preempt_cycle(sessionmaker)
    assert cycle.released == [running_id] and final.preempted == []
    assert await task_state(sessionmaker, running_id) == "queued"  # жертва вернулась в очередь, а не осталась на паузе
    async with transaction(owner_sessionmaker) as session:
        assert (await session.execute(text("SELECT run_now_at FROM tasks WHERE id = :t"), {"t": uuid.UUID(target)})).scalar_one() is None


async def test_nothing_is_preempted_when_there_is_room_or_no_checkpoint_or_the_gate_is_closed(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)  # восемь мест
    _, lead = await leader(sessionmaker)
    running, waiting = await enqueue(sessionmaker, owner_sessionmaker, (1, 30), (1, 0))
    await orchestrator.dispatch_cycle(sessionmaker, lead, FakePlanner(skip={waiting}), FakeActuator(sessionmaker))
    await request(sessionmaker, waiting)
    assert (await preemption.preempt_cycle(sessionmaker)).preempted == []  # место есть: вытеснять нечего

    await boot(sessionmaker, caps=ONE_EXECUTOR)
    stalled = (await preemption.preempt_cycle(sessionmaker))
    assert stalled.preempted == [] and stalled.waiting == 1  # нет чекпоинта — жертвы нет, работа не теряется
    assert await task_state(sessionmaker, running) == "running"

    async with transaction(sessionmaker) as session:
        control = await system.get_system_control(session)
        await system.pause_system(session, expected_revision=control.revision, reason="проверка")
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, waiting)
        await refused(ErrorCode.system_paused, preemption.request_run_now(session, waiting, expected_revision=snap.revision))


async def test_run_now_needs_a_plain_queued_task_and_a_fresh_revision(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker, caps=ONE_EXECUTOR)
    _, lead = await leader(sessionmaker)
    first, second = await enqueue(sessionmaker, owner_sessionmaker, (1, 30), (1, 0))
    run = await run_one(sessionmaker, lead, checkpoint=False)
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, run.task_id)
        await refused(ErrorCode.state_conflict, preemption.request_run_now(session, run.task_id, expected_revision=snap.revision))
    other = second if run.task_id == first else first
    async with transaction(sessionmaker) as session:
        await refused(ErrorCode.stale_revision, preemption.request_run_now(session, other, expected_revision="999"))
        snap = await tasks.get_task_snapshot(session, other)
        await tasks.pause_task(session, other, expected_revision=snap.revision, reason="пауза владельца")
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, other)
        await refused(ErrorCode.state_conflict, preemption.request_run_now(session, other, expected_revision=snap.revision))


async def test_repeated_run_now_is_idempotent_and_http_command_works(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker, caps=ONE_EXECUTOR)
    _, lead = await leader(sessionmaker)
    first, second = await enqueue(sessionmaker, owner_sessionmaker, (1, 30), (1, 0))
    await run_one(sessionmaker, lead)
    running = await _running(sessionmaker, first, second)
    queued = second if running == first else first
    async with transaction(sessionmaker) as session:
        task_owner = await session.scalar(text("SELECT created_by FROM tasks WHERE id = :id"), {"id": uuid.UUID(queued)})
    app = create_app(sessionmaker, FixedOwnerAuthenticator(task_owner))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        async with transaction(sessionmaker) as session:
            revision = (await tasks.get_task_snapshot(session, queued)).revision
        body = {"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": revision, "payload": {}}
        done = await client.post(f"/api/tasks/{queued}/run-now", json=body)
        assert done.status_code == 200, done.text
        assert done.json()["result"]["task_id"] == queued
        stale = await client.post(f"/api/tasks/{queued}/run-now", json={**body, "command_id": str(uuid.uuid4())})
        assert stale.status_code == 409, stale.text  # ревизия уже выросла от метки
    assert (await request(sessionmaker, queued)).task_id == queued  # свежая ревизия: повтор метку не дублирует


async def _running(sessionmaker, *ids):
    for task_id in ids:
        if await task_state(sessionmaker, task_id) == "running":
            return task_id
    raise AssertionError("нет запущенной")


async def test_starvation_alert_is_sent_once_per_waiting_episode_with_a_coarse_reason(sessionmaker, owner_sessionmaker, recorded_events):
    await boot(sessionmaker, caps=ONE_EXECUTOR)
    _, lead = await leader(sessionmaker)
    first, second = await enqueue(sessionmaker, owner_sessionmaker, (5, 200), (1, 180))
    await run_one(sessionmaker, lead, checkpoint=False)
    assert await preemption.alert_starving(sessionmaker, alert_after=timedelta(hours=2)) == [preemption.StarvationAlert(second, "resources")]
    assert await preemption.alert_starving(sessionmaker, alert_after=timedelta(hours=2)) == []  # повторно не шлём
    assert [e.payload for e in recorded_events if e.event_type == "task.queue_alerted"] == [{"reason": "resources"}]

    async with transaction(owner_sessionmaker) as session:  # постановка в очередь после алерта — новый эпизод
        await session.execute(
            text("UPDATE tasks SET queue_alerted_at = now() - interval '5 hours', queued_at = now() - interval '3 hours' WHERE id = :id"),
            {"id": uuid.UUID(second)},
        )
    again = await preemption.alert_starving(sessionmaker, alert_after=timedelta(hours=2))
    assert [a.task_id for a in again] == [second]
    assert await preemption.alert_starving(sessionmaker, alert_after=timedelta(hours=4)) == []  # пока молод — не голодает


async def test_a_short_wait_or_a_paused_task_is_not_starving(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    (young, old) = await enqueue(sessionmaker, owner_sessionmaker, (1, 5), (1, 300))
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, old)
        await tasks.pause_task(session, old, expected_revision=snap.revision, reason="пауза владельца")
    assert await preemption.alert_starving(sessionmaker, alert_after=timedelta(hours=2)) == []
    assert young
