"""Гейты запуска на PostgreSQL: C14 (сеть) и C12 (ресурсы) закрывают запуск и исходящую работу, освобождение — по подтверждению."""

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from swarmdeck.core.db import transaction
from swarmdeck.core.models.resources import HostContext
from swarmdeck.gateway.models import StaticSources
from swarmdeck.gateway.relay import Gateway
from swarmdeck.services import leases, readiness, resources, tasks
from swarmdeck.services.common import load_singleton
from swarmdeck.testing.factories import digest
from swarmdeck.testing.gateway import Upstream, auth_of, chat_body, paid_spec, snapshot, source_of
from swarmdeck.testing.hosts import CAPS, EXECUTOR, FREE, MIB, prepare_host, verify_host
from swarmdeck.testing.runs import make_dispatch_ready, start_run
from swarmdeck.wire.c12_resource import ResourceLeaseState as S
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

ONE_EXECUTOR = {**CAPS, "ram_bytes": EXECUTOR["ram_bytes"]}


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def refused(code, awaitable):
    with pytest.raises(SwarmError) as caught:
        await awaitable
    assert caught.value.code is code, caught.value
    return caught.value


async def counts(owner_sessionmaker):
    async with transaction(owner_sessionmaker) as session:
        runs = (await session.execute(text("SELECT count(*) FROM agent_runs"))).scalar_one()
        held = (await session.execute(text("SELECT count(*) FROM resource_leases"))).scalar_one()
    return runs, held


async def new_task(sessionmaker):
    async with transaction(sessionmaker) as session:
        created = await tasks.create_task(session, goal="Синтетическая задача", created_by=uuid.uuid4())
    return created


async def start(sessionmaker, created, holder):
    async with transaction(sessionmaker) as session:
        return await leases.start_task(
            session, created.task_id, expected_revision=created.revision, holder_id=holder,
            prompt_bundle_id=uuid.uuid4(), adapter_digest=digest("gate-adapter"),
        )


async def ready_host(sessionmaker, **kw):
    holder = uuid.uuid4()
    await make_dispatch_ready(sessionmaker, holder)
    if kw:
        async with transaction(sessionmaker) as session:
            await prepare_host(session, **kw)
    return holder


async def executor_leases(sessionmaker, run_id):
    async with transaction(sessionmaker) as session:
        return await resources.list_leases(session, run_id=run_id, include_released=True)


async def release_all(sessionmaker, run_id):
    async with transaction(sessionmaker) as session:
        for lease in await resources.list_leases(session, run_id=run_id):
            await resources.begin_release(session, lease.resource_lease_id)
            await resources.confirm_released(session, lease.resource_lease_id, ack_id=uuid.uuid4(), absence_confirmed=True)


async def test_starting_a_task_reserves_the_executor_lease_for_that_run(sessionmaker):
    run = await start_run(sessionmaker, first_heartbeat=False)
    (lease,) = await executor_leases(sessionmaker, run.run_id)
    assert (lease.kind.value, lease.state, lease.run_id, lease.task_id) == ("executor", S.reserved, run.run_id, run.task_id)
    assert lease.ram_bytes == EXECUTOR["ram_bytes"] and lease.physical_ref is None
    async with transaction(sessionmaker) as session:
        assert (await resources.get_usage(session)).committed.ram_bytes == EXECUTOR["ram_bytes"]


async def test_no_room_leaves_the_task_queued_and_leaves_no_trace(sessionmaker, owner_sessionmaker):
    holder = await ready_host(sessionmaker, caps=ONE_EXECUTOR)
    first = await new_task(sessionmaker)
    started = await start(sessionmaker, first, holder)
    second = await new_task(sessionmaker)

    error = await refused(ErrorCode.resource_wait, start(sessionmaker, second, holder))
    assert error.retryable and error.retry_after_ms
    assert await counts(owner_sessionmaker) == (1, 1)
    async with transaction(sessionmaker) as session:
        waiting = await tasks.get_task_snapshot(session, second.task_id)
    assert waiting.state.value == "queued" and waiting.active_run_id is None and waiting.revision == second.revision

    async with transaction(sessionmaker) as session:  # первый запуск закончился, но процесс ещё не подтверждён исчезнувшим
        await leases.revoke_lease(session, started.run_id)
    (lease,) = await executor_leases(sessionmaker, started.run_id)
    assert lease.state is S.releasing
    await refused(ErrorCode.resource_wait, start(sessionmaker, second, holder))  # место всё ещё занято

    await release_all(sessionmaker, started.run_id)
    assert (await start(sessionmaker, second, holder)).run_id  # подтверждённое освобождение вернуло место


@pytest.mark.parametrize(
    "change",
    [
        {"network_generation": 2},
        {"boot_id": uuid.UUID(int=0xB00B)},
        {"policy_digest": digest("changed-policy")},
    ],
)
async def test_an_old_network_proof_gives_zero_launches_and_zero_allocations(sessionmaker, owner_sessionmaker, change):
    holder = await ready_host(sessionmaker)
    async with transaction(sessionmaker) as session:
        ctx = await load_singleton(session, HostContext)
        await readiness.declare_host_context(session, expected_revision=str(ctx.revision), **change)
    created = await new_task(sessionmaker)

    await refused(ErrorCode.network_not_ready, start(sessionmaker, created, holder))
    assert await counts(owner_sessionmaker) == (0, 0)  # ни запуска, ни выделения

    async with transaction(sessionmaker) as session:
        await verify_host(session)  # новая проверка по новому контексту
    assert (await start(sessionmaker, created, holder)).run_id


async def test_a_missing_readiness_record_blocks_launch_even_with_the_dispatch_flag(sessionmaker, owner_sessionmaker):
    holder = await ready_host(sessionmaker)
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("DELETE FROM network_readiness"))
    created = await new_task(sessionmaker)
    await refused(ErrorCode.network_not_ready, start(sessionmaker, created, holder))
    assert await counts(owner_sessionmaker) == (0, 0)


async def test_stale_metrics_block_launch_and_fresh_ones_open_it(sessionmaker, owner_sessionmaker):
    holder = await ready_host(sessionmaker)
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE resource_metrics SET measured_at = now() - interval '1 hour'"))
    created = await new_task(sessionmaker)
    await refused(ErrorCode.resource_wait, start(sessionmaker, created, holder))
    assert await counts(owner_sessionmaker) == (0, 0)

    async with transaction(sessionmaker) as session:
        await resources.record_metrics(session, **FREE)
    assert (await start(sessionmaker, created, holder)).run_id


async def test_every_way_a_run_ends_moves_its_lease_to_releasing_and_never_straight_to_released(sessionmaker):
    # завершение задачи
    run = await start_run(sessionmaker)
    async with transaction(sessionmaker) as session:
        await tasks.finish_task(
            session, run.task_id, run_id=run.run_id, run_token=run.run_token,
            expected_revision=await task_revision_in(session, run.task_id), outcome="completed", summary="готово",
        )
    assert [item.state for item in await executor_leases(sessionmaker, run.run_id)] == [S.releasing]

    # отмена задачи владельцем
    run = await start_run(sessionmaker, holder_id=run.holder_id, prepare_dispatch=False)
    async with transaction(sessionmaker) as session:
        await tasks.cancel_task(session, run.task_id, expected_revision=await task_revision_in(session, run.task_id))
    assert [item.state for item in await executor_leases(sessionmaker, run.run_id)] == [S.releasing]

    # отзыв lease'а и подтверждение остановки: повтор безопасен
    run = await start_run(sessionmaker, holder_id=run.holder_id, prepare_dispatch=False)
    async with transaction(sessionmaker) as session:
        await leases.revoke_lease(session, run.run_id)
    assert [item.state for item in await executor_leases(sessionmaker, run.run_id)] == [S.releasing]
    async with transaction(sessionmaker) as session:
        await leases.confirm_run_stopped(session, run.run_id, expected_revision=await task_revision_in(session, run.task_id))
    assert [item.state for item in await executor_leases(sessionmaker, run.run_id)] == [S.releasing]


async def task_revision_in(session, task_id):
    return (await tasks.get_task_snapshot(session, task_id)).revision


async def test_a_launch_that_provably_never_started_still_waits_for_the_release_confirmation(sessionmaker):
    run = await start_run(sessionmaker, first_heartbeat=False)
    async with transaction(sessionmaker) as session:
        await leases.record_start_outcome(
            session, run.task_id, run_id=run.run_id,
            expected_revision=await task_revision_in(session, run.task_id), outcome="not_started",
        )
    assert [item.state for item in await executor_leases(sessionmaker, run.run_id)] == [S.releasing]


async def test_a_pause_by_the_owner_releases_the_executor_after_confirmation_not_before(sessionmaker):
    run = await start_run(sessionmaker)
    async with transaction(sessionmaker) as session:
        await tasks.pause_task(
            session, run.task_id, expected_revision=await task_revision_in(session, run.task_id), reason="пауза"
        )
    assert [item.state for item in await executor_leases(sessionmaker, run.run_id)] == [S.releasing]
    async with transaction(sessionmaker) as session:
        assert (await resources.get_usage(session)).committed.ram_bytes == EXECUTOR["ram_bytes"]  # ещё занято


async def test_a_run_may_hold_only_one_live_executor_lease(sessionmaker, owner_sessionmaker):
    run = await start_run(sessionmaker)
    with pytest.raises(IntegrityError):
        async with transaction(sessionmaker) as session:
            await resources.reserve(session, kind="executor", task_id=uuid.UUID(run.task_id), run_id=run.run_id)
    assert (await counts(owner_sessionmaker))[1] == 1


async def test_outgoing_work_through_the_gateway_needs_a_fresh_network_proof(sessionmaker, owner_sessionmaker):
    run = await start_run(sessionmaker, capabilities=("llm.paid",))
    upstream = Upstream()
    gateway = Gateway(sessionmaker, StaticSources(source_of(paid_spec())), transport=upstream.transport())
    try:
        async def call():
            return await gateway.chat(
                auth=auth_of(run, "llm.paid"), run_token=run.run_token, raw_body=chat_body(),
                idempotency_key=uuid.uuid4(), correlation_id="c",
            )

        assert (await call()).status == 200 and upstream.sent == 1

        async with transaction(sessionmaker) as session:  # поколение сети сменилось: старое доказательство не действует
            ctx = await load_singleton(session, HostContext)
            await readiness.declare_host_context(session, expected_revision=str(ctx.revision), network_generation=2)
        before = await snapshot(owner_sessionmaker)
        await refused(ErrorCode.network_not_ready, call())
        after = await snapshot(owner_sessionmaker)
        assert upstream.sent == 1  # ни одной отправки
        assert len(after["operations"]) == len(before["operations"])  # и ни одной новой операции

        async with transaction(sessionmaker) as session:  # управление остаётся: heartbeat и чтение не закрыты
            assert (await leases.heartbeat(session, run.run_token)).run_epoch
            assert (await tasks.get_task_snapshot(session, run.task_id)).state.value == "running"
    finally:
        await gateway.registry.wait_idle(5)
        await gateway.aclose()


async def test_the_database_can_prove_which_runs_hold_resources(sessionmaker, owner_sessionmaker):
    run = await start_run(sessionmaker)
    async with transaction(owner_sessionmaker) as session:
        row = (
            await session.execute(
                text(
                    "SELECT r.state, r.run_id, a.status FROM resource_leases r JOIN agent_runs a USING (run_id) "
                    "WHERE r.kind = 'executor'"
                )
            )
        ).one()
    assert (row.state, str(row.run_id), row.status) == ("reserved", run.run_id, "running")
    assert MIB  # объёмы заданы профилем, а не данными запроса
