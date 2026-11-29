"""Режим «без hostctl»: рабочий процесс сам объявляет хост, ведёт метрики и готовность и подтверждает СТОП за песочницы."""

import uuid

import pytest
from test_worker import Models, build, j, make_task, prompts, settle, state

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import SystemControl
from swarmdeck.runtime import local_host
from swarmdeck.runtime.local_host import LocalHost
from swarmdeck.services import readiness, stop
from swarmdeck.services.common import load_singleton
from swarmdeck.testing.reports import GOOD_REPORT, GOOD_SELF_CHECK
from swarmdeck.wire.c15_system import AckState, BarrierState

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=91)
GIB = 1024**3
MEASURED = {
    "ram_free_bytes": 6 * GIB, "cpu_free_millicores": 3000, "pids_free": 20000, "disk_free_bytes": 50 * GIB, "inodes_free": 900_000,
}


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


def with_local_host(sessionmaker, tmp_path, models, measured=MEASURED):
    worker, actuator = build(sessionmaker, tmp_path, models)
    host = LocalHost(sessionmaker, data_dir=str(tmp_path), measure_fn=lambda _: dict(measured))
    worker._local_host, worker.stop_participant._local_sandbox = host, True
    return worker, host


async def seed_prompts(sessionmaker):
    async with transaction(sessionmaker) as session:
        await prompts.seed_defaults(session, author_id=OWNER)


async def snapshot(sessionmaker):
    async with transaction(sessionmaker) as session:
        control = await load_singleton(session, SystemControl)
        return control.dispatch_ready, (await readiness.evaluate(session)).valid


async def test_without_hostctl_the_system_is_not_ready_and_the_local_host_makes_it_ready_honestly(sessionmaker, tmp_path):
    await seed_prompts(sessionmaker)
    assert await snapshot(sessionmaker) == (False, False)
    _, host = with_local_host(sessionmaker, tmp_path, Models())
    await host.tick()
    assert await snapshot(sessionmaker) == (True, True)
    async with transaction(sessionmaker) as session:
        record = (await readiness.evaluate(session)).readiness
        ctx = await readiness.get_host_context(session)
    assert record.limitations == local_host.LIMITATIONS and record.environment == local_host.ENVIRONMENT
    assert [f.flow_id for f in record.flow_results] == ["sandbox-internet"] and ctx.environment == "local_host"
    before = record.readiness_id
    await host.tick()  # идемпотентно: действующая готовность не переписывается на каждом проходе
    async with transaction(sessionmaker) as session:
        assert (await readiness.evaluate(session)).readiness.readiness_id == before


async def test_unmeasured_resources_leave_the_pool_unconfigured_and_nothing_is_ready(sessionmaker, tmp_path):
    _, host = with_local_host(sessionmaker, tmp_path, Models(), measured=dict(MEASURED, ram_free_bytes=None))
    await host.tick()
    assert await snapshot(sessionmaker) == (False, False)


async def test_a_queued_task_runs_through_the_worker_with_only_the_local_host(sessionmaker, tmp_path):
    await seed_prompts(sessionmaker)
    models = Models()
    models.scripts["найти кредиты"] = [j(action="finish", outcome="completed", summary="готово", report=GOOD_REPORT, self_check=GOOD_SELF_CHECK)]
    worker, _ = with_local_host(sessionmaker, tmp_path, models)
    task = await make_task(sessionmaker, "найти кредиты")
    first = await worker.tick()
    assert first.leader and first.started == 1
    await settle(worker)
    snap = await state(sessionmaker, task)
    assert snap.state.value == "done"


async def test_stop_completes_and_can_be_released_without_hostctl(sessionmaker, tmp_path):
    await seed_prompts(sessionmaker)
    worker, _ = with_local_host(sessionmaker, tmp_path, Models())
    await worker.tick()
    async with transaction(sessionmaker) as session:
        await stop.configure_participant(session, "gateway", configured=True)
    await worker.stop_participant.start()
    try:
        async with transaction(sessionmaker) as session:
            barrier = (await stop.request_stop(session))[0]
        await worker.stop_participant.tick()
        async with transaction(sessionmaker) as session:
            await stop.acknowledge(
                session, participant="gateway", barrier_id=uuid.UUID(barrier.barrier_id), stop_epoch=int(barrier.stop_epoch),
                state=AckState.stopped, pending_refs=[],
            )
            final = (await stop.get_system_snapshot(session)).stop_barrier
        acks = {a.participant: a.state for a in final.acks}
        assert acks["sandbox_actuator"] is AckState.stopped and final.state is BarrierState.stopped
        await worker.tick()  # паузы нет смысла обходить: готовность жива и после СТОП, снять его можно
        async with transaction(sessionmaker) as session:
            snap = await stop.get_system_snapshot(session)
            released = await stop.resume(session, barrier_id=uuid.UUID(barrier.barrier_id), expected_revision=snap.revision)
        assert not released.paused
    finally:
        await worker.stop_participant.aclose()
