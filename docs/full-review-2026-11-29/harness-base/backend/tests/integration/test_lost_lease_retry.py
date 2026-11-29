"""ORCH-08д: перевыдача после потери аренды идёт с паузой и не бесконечна.

Что защищает:
1. Упавший исполнитель не превращает задачу в бесконечный цикл «взял → упал → сразу взял».
2. Пауза реально откладывает выдачу (`list_candidates` не видит задачу до `retry_after`).
3. После исчерпания попыток задача честно завершается `failed`, а не крутится вечно.

Числа те же, что в роевой очереди: 1 и 2 минуты, затем провал.
"""

import pytest
from sqlalchemy import text
from test_orchestrator import FakeActuator, FakePlanner, boot, enqueue, leader

from swarmdeck.core.db import transaction
from swarmdeck.services import leases, orchestrator, tasks

pytestmark = pytest.mark.pg


async def dispatch_one(sessionmaker, lead, task_id):
    """Один штатный цикл выдачи: возвращает запуск именно этой задачи."""
    report = await orchestrator.dispatch_cycle(sessionmaker, lead, FakePlanner(), FakeActuator(sessionmaker))
    started = [run for run in report.started if run.task_id == task_id]
    assert len(started) == 1, f"выдач: {len(report.started)}, нужная задача не выдана"
    return started[0]


async def lose(sessionmaker, run):
    """Исполнитель пропал: запуск закрывается как `lost` тем же путём, что и recovery."""
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, run.task_id)
        await leases.recover_lost_run(session, run.run_id, expected_revision=snap.revision)


async def task_row(owner_sessionmaker, task_id):
    async with transaction(owner_sessionmaker) as session:
        return (await session.execute(
            text("SELECT state, retry_count, retry_after, result_outcome,"
                 " EXTRACT(EPOCH FROM (retry_after - now())) AS seconds"
                 " FROM tasks WHERE id = :t"), {"t": task_id}
        )).one()


async def candidates(sessionmaker):
    async with transaction(sessionmaker) as session:
        return {c.task_id for c in await orchestrator.list_candidates(session)}


async def pass_the_pause(owner_sessionmaker, task_id):
    async with transaction(owner_sessionmaker) as session:
        await session.execute(
            text("UPDATE tasks SET retry_after = now() - interval '1 second' WHERE id = :t"), {"t": task_id}
        )


async def test_a_lost_lease_is_requeued_with_a_pause_and_is_not_visible_until_it_passes(
    sessionmaker, owner_sessionmaker
):
    await boot(sessionmaker)
    _, lead = await leader(sessionmaker)
    (task_id,) = await enqueue(sessionmaker, owner_sessionmaker, (1, 0))
    run = await dispatch_one(sessionmaker, lead, task_id)

    await lose(sessionmaker, run)
    row = await task_row(owner_sessionmaker, task_id)
    assert row.state == "queued" and row.retry_count == 1
    assert 50 <= row.seconds <= 61  # пауза около минуты
    assert task_id not in await candidates(sessionmaker)  # до конца паузы задача не выдаётся

    await pass_the_pause(owner_sessionmaker, task_id)
    assert task_id in await candidates(sessionmaker)


async def test_the_pause_grows_and_then_the_task_fails_instead_of_looping_forever(
    sessionmaker, owner_sessionmaker
):
    await boot(sessionmaker)
    _, lead = await leader(sessionmaker)
    (task_id,) = await enqueue(sessionmaker, owner_sessionmaker, (1, 0))
    run = await dispatch_one(sessionmaker, lead, task_id)

    await lose(sessionmaker, run)
    first = await task_row(owner_sessionmaker, task_id)
    assert (first.retry_count, round(first.seconds)) == (1, 60)

    await pass_the_pause(owner_sessionmaker, task_id)
    run = await dispatch_one(sessionmaker, lead, task_id)
    await lose(sessionmaker, run)
    second = await task_row(owner_sessionmaker, task_id)
    assert (second.retry_count, round(second.seconds)) == (2, 120)  # пауза растёт

    await pass_the_pause(owner_sessionmaker, task_id)
    run = await dispatch_one(sessionmaker, lead, task_id)
    await lose(sessionmaker, run)
    final = await task_row(owner_sessionmaker, task_id)
    # Третья потеря исчерпывает попытки: честный провал, а не возврат в очередь.
    assert final.state == "failed" and final.result_outcome == "failed"
    assert final.retry_after is None and final.retry_count == leases.MAX_LOST_RETRIES + 1
    assert task_id not in await candidates(sessionmaker)