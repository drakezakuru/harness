"""ORCH-09: планировщик согласованных jobs — слот один раз, catch-up, паузы, гонки, реестр (PostgreSQL)."""

import asyncio
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from test_orchestrator import boot
from test_worker import Models, build

from swarmdeck.core.db import transaction
from swarmdeck.services import scheduler, system
from swarmdeck.services.scheduler import JobSpec
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

EVERY_MINUTE = {"kind": "cron", "timezone": "UTC", "expression": "* * * * *"}
HOURLY = {"kind": "cron", "timezone": "UTC", "expression": "0 * * * *"}


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


class Calls:
    def __init__(self, *, fail=False, delay=0.0):
        self.seen: list[tuple[str, datetime]] = []
        self.fail, self.delay = fail, delay

    async def __call__(self, job, due):
        self.seen.append((job.job_key, due))
        await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("секрет-sk-123 не должен попасть в журнал")
        return "ok"


async def make(sessionmaker, owner_sessionmaker, name="backup", schedule=EVERY_MINUTE, behind=3 * 3600, **kw):
    async with transaction(sessionmaker) as session:
        job = await scheduler.create_job(session, name=name, schedule=schedule, **kw)
    await age(owner_sessionmaker, job, behind)
    return job


async def age(owner_sessionmaker, job, behind):
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE scheduler_jobs SET last_due_at = now() - make_interval(secs => :b) WHERE job_id = :j"), {"b": behind, "j": job.job_id})


async def runs(owner_sessionmaker):
    async with transaction(owner_sessionmaker) as session:
        return (await session.execute(text("SELECT status, detail, due_at FROM scheduler_runs ORDER BY claimed_at"))).all()


async def test_a_due_slot_runs_once_and_is_not_repeated(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    await make(sessionmaker, owner_sessionmaker)
    calls = Calls()
    registry = {"backup": JobSpec(calls)}
    report = await scheduler.tick(sessionmaker, registry)
    assert report.succeeded == ["backup"] and len(calls.seen) == 1
    assert (await scheduler.tick(sessionmaker, registry)).succeeded == [] and len(calls.seen) == 1
    assert [r[0] for r in await runs(owner_sessionmaker)] == ["succeeded"]


async def test_missed_slots_collapse_into_one_catch_up(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    await make(sessionmaker, owner_sessionmaker, schedule=HOURLY, behind=3 * 86400)
    calls = Calls()
    await scheduler.tick(sessionmaker, {"backup": JobSpec(calls)})
    await scheduler.tick(sessionmaker, {"backup": JobSpec(calls)})
    assert len(calls.seen) == 1 and calls.seen[0][1].minute == 0 and calls.seen[0][1] <= datetime.now(UTC)


async def test_a_failed_job_is_recorded_without_details_and_its_slot_is_not_retried(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    await make(sessionmaker, owner_sessionmaker)
    calls = Calls(fail=True)
    registry = {"backup": JobSpec(calls)}
    report = await scheduler.tick(sessionmaker, registry)
    await scheduler.tick(sessionmaker, registry)
    assert report.failed == ["backup"] and len(calls.seen) == 1
    status, detail, _ = (await runs(owner_sessionmaker))[0]
    assert (status, detail) == ("failed", "RuntimeError") and "sk-123" not in str(detail)


async def test_pause_holds_slots_and_resume_runs_one_catch_up(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    await make(sessionmaker, owner_sessionmaker)
    calls = Calls()
    registry = {"backup": JobSpec(calls)}
    async with transaction(sessionmaker) as session:
        control = await system.get_system_control(session)
        await system.pause_system(session, expected_revision=control.revision, reason="СТОП")
    report = await scheduler.tick(sessionmaker, registry)
    assert report.gated == "paused" and calls.seen == [] and await runs(owner_sessionmaker) == []
    async with transaction(sessionmaker) as session:
        control = await system.get_system_control(session)
        await system.resume_system(session, expected_revision=control.revision)
    await scheduler.tick(sessionmaker, registry)
    assert len(calls.seen) == 1


async def test_a_network_job_waits_for_readiness_but_a_local_job_does_not(sessionmaker, owner_sessionmaker):
    async with transaction(sessionmaker) as session:  # dispatch_ready есть, сеть не готова
        control = await system.get_system_control(session)
        await system.set_dispatch_ready(session, expected_revision=control.revision, ready=True)
    await make(sessionmaker, owner_sessionmaker, name="source_sweep", subject="p1")
    await make(sessionmaker, owner_sessionmaker, name="retention")
    net, local = Calls(), Calls()
    report = await scheduler.tick(sessionmaker, {"source_sweep": JobSpec(net, needs_network=True), "retention": JobSpec(local)})
    assert report.postponed == ["source_sweep"] and net.seen == [] and len(local.seen) == 1
    await boot(sessionmaker)
    await scheduler.tick(sessionmaker, {"source_sweep": JobSpec(net, needs_network=True)})
    assert len(net.seen) == 1  # слот не потерян


async def test_without_dispatch_ready_nothing_runs(sessionmaker, owner_sessionmaker):
    await make(sessionmaker, owner_sessionmaker)
    calls = Calls()
    assert (await scheduler.tick(sessionmaker, {"backup": JobSpec(calls)})).gated == "no_authority" and calls.seen == []


async def test_two_concurrent_ticks_execute_the_slot_once(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    await make(sessionmaker, owner_sessionmaker)
    calls = Calls(delay=0.2)
    registry = {"backup": JobSpec(calls)}
    await asyncio.gather(*(scheduler.tick(sessionmaker, registry) for _ in range(4)))
    assert len(calls.seen) == 1 and len(await runs(owner_sessionmaker)) == 1


async def test_a_job_without_a_handler_is_left_alone_and_disabled_jobs_do_not_run(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    await make(sessionmaker, owner_sessionmaker, name="usage_rollup")
    off = await make(sessionmaker, owner_sessionmaker, name="retention", enabled=False)
    calls = Calls()
    report = await scheduler.tick(sessionmaker, {"retention": JobSpec(calls)})
    assert calls.seen == [] and report.succeeded == [] and await runs(owner_sessionmaker) == []
    async with transaction(sessionmaker) as session:
        await scheduler.set_enabled(session, off.job_id, expected_revision=off.revision, enabled=True)
    await scheduler.tick(sessionmaker, {"retention": JobSpec(calls)})
    assert calls.seen == []  # включение не догоняет слоты выключенного времени


async def test_registry_accepts_new_jobs_and_refuses_invalid_schedules(sessionmaker):
    async with transaction(sessionmaker) as session:
        # канон 2026-10-15 (сняты A9/B31/B36): автопроверка моделей и новые jobs разрешены
        for name in ("verify_cron", "model_verification", "first_research"):
            assert (await scheduler.create_job(session, name=name, schedule=EVERY_MINUTE)).enabled
        with pytest.raises(SwarmError) as info:
            await scheduler.create_job(session, name="backup", schedule={"kind": "cron", "timezone": "UTC", "expression": "@daily"})
        assert info.value.code is ErrorCode.validation_error and info.value.field_errors[0].field == "expression"
        job = await scheduler.create_job(session, name="backup", schedule=EVERY_MINUTE)
        assert job.enabled
        with pytest.raises(SwarmError) as info:
            await scheduler.create_job(session, name="backup", schedule=EVERY_MINUTE)
        assert info.value.code is ErrorCode.state_conflict
        assert not (await scheduler.create_job(session, name="balance_snapshot", schedule=EVERY_MINUTE)).enabled  # включается из панели
        # новые jobs канона 2026-10-15 тоже выключены по умолчанию
        assert not (await scheduler.create_job(session, name="proxy_probe", schedule=EVERY_MINUTE)).enabled
        assert not (await scheduler.create_job(session, name="competitor_angle", schedule=EVERY_MINUTE)).enabled


async def test_schedule_edits_use_cas_and_do_not_replay_old_slots(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    job = await make(sessionmaker, owner_sessionmaker)
    async with transaction(sessionmaker) as session:
        edited = await scheduler.update_schedule(session, job.job_id, expected_revision=1, schedule=HOURLY)
    assert edited.revision == 2 and edited.schedule == HOURLY
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as info:
            await scheduler.update_schedule(session, job.job_id, expected_revision=1, schedule=EVERY_MINUTE)
        assert info.value.code is ErrorCode.stale_revision
    calls = Calls()
    await scheduler.tick(sessionmaker, {"backup": JobSpec(calls)})
    assert calls.seen == []  # точка отсчёта сдвинута на момент правки
    assert len(scheduler.preview_schedule(HOURLY, datetime.now(UTC))) == 5


async def test_a_claim_without_an_outcome_becomes_unknown_and_is_never_rerun(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    job = await make(sessionmaker, owner_sessionmaker)
    async with transaction(owner_sessionmaker) as session:
        await session.execute(
            text("INSERT INTO scheduler_runs (run_id, job_id, schedule_revision, due_at, status, claimed_at) VALUES (:r, :j, 1, now() - interval '2 hours', 'claimed', now() - interval '2 hours')"),
            {"r": uuid.uuid4(), "j": job.job_id},
        )
    report = await scheduler.tick(sessionmaker, {"backup": JobSpec(Calls())})
    assert report.stale == 1 and (await runs(owner_sessionmaker))[0][0] == "unknown"


async def test_the_worker_runs_scheduled_jobs_on_a_tick(sessionmaker, owner_sessionmaker, tmp_path):
    await boot(sessionmaker)
    await make(sessionmaker, owner_sessionmaker)
    calls = Calls()
    worker, _ = build(sessionmaker, tmp_path, Models())
    worker._jobs = {"backup": JobSpec(calls)}
    report = await worker.tick()
    assert report.leader and report.jobs == 1 and len(calls.seen) == 1
