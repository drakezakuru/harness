"""C12 на PostgreSQL: атомарный допуск по потолкам, неизвестные метрики, сироты и освобождение только по подтверждению."""

import asyncio
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from swarmdeck.core.db import transaction
from swarmdeck.core.models.resources import ResourceProfile
from swarmdeck.services import resources
from swarmdeck.services.common import load_singleton
from swarmdeck.testing.hosts import CAPS, EXECUTOR, FREE, GIB, MIB, prepare_host
from swarmdeck.wire.c12_resource import ResourceLeaseState as S
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

PHYSICAL = "container-7f"


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


def small(**kw):
    """Размер lease'а: по умолчанию 1 ГиБ ОЗУ, остальное по нулям (нулевые измерения метрик не требуют)."""
    values = {"ram_bytes": GIB, "cpu_millicores": 0, "pids": 0, "disk_bytes": 0, "inodes": 0}
    values.update(kw)
    return values


async def host(sessionmaker, **kw):
    async with transaction(sessionmaker) as session:
        await prepare_host(session, verify=False, **kw)


async def reserve(sessionmaker, kind="browser_process", request=None, **kw):
    async with transaction(sessionmaker) as session:
        lease = await resources.reserve(session, kind=kind, request=request if request is not None else small(), **kw)
        await session.flush()
        return lease


async def refused(code, awaitable):
    with pytest.raises(SwarmError) as caught:
        await awaitable
    assert caught.value.code is code, caught.value
    return caught.value


async def usage(sessionmaker):
    async with transaction(sessionmaker) as session:
        return await resources.get_usage(session)


async def lease_rows(owner_sessionmaker):
    async with transaction(owner_sessionmaker) as session:
        return (await session.execute(text("SELECT state, ram_bytes FROM resource_leases ORDER BY created_at"))).all()


async def test_an_unconfigured_pool_admits_nothing(sessionmaker, owner_sessionmaker):
    await refused(ErrorCode.resource_wait, reserve(sessionmaker))
    assert await lease_rows(owner_sessionmaker) == []
    assert (await usage(sessionmaker)).configured is False


async def test_an_executor_defaults_to_the_profile_size_and_is_reserved(sessionmaker):
    await host(sessionmaker)
    async with transaction(sessionmaker) as session:
        lease = await resources.reserve(session, kind="executor")
        await session.flush()
    assert lease.state is S.reserved and lease.physical_ref is None and lease.revision == "1"
    assert (lease.ram_bytes, lease.cpu_millicores, lease.pids) == (EXECUTOR["ram_bytes"], 1000, 256)
    used = await usage(sessionmaker)
    assert used.committed.ram_bytes == EXECUTOR["ram_bytes"] and used.available.ram_bytes == CAPS["ram_bytes"] - EXECUTOR["ram_bytes"]


async def test_other_kinds_need_an_explicit_size_and_a_real_ram_amount(sessionmaker):
    await host(sessionmaker)
    async with transaction(sessionmaker) as session:
        await refused(ErrorCode.validation_error, resources.reserve(session, kind="browser_context"))
    for bad in (small(ram_bytes=0), small(ram_bytes=-1), {"ram_bytes": 1}):
        async with transaction(sessionmaker) as session:
            await refused(ErrorCode.validation_error, resources.reserve(session, kind="browser_process", request=bad))
    async with transaction(sessionmaker) as session:
        await refused(ErrorCode.validation_error, resources.reserve(session, kind="gpu", request=small()))
        await refused(ErrorCode.not_found, resources.reserve(session, kind="display_vnc", request=small(), shared_base_ref=uuid.uuid4()))


@pytest.mark.parametrize("dimension", ["ram_bytes", "cpu_millicores", "pids", "disk_bytes", "inodes"])
async def test_every_dimension_has_its_own_ceiling(sessionmaker, owner_sessionmaker, dimension):
    await host(sessionmaker)
    request = small(**{dimension: CAPS[dimension] + 1})
    await refused(ErrorCode.resource_wait, reserve(sessionmaker, request=request))
    assert await lease_rows(owner_sessionmaker) == []  # отказ не оставляет следов

    exact = small(**{dimension: CAPS[dimension]}) if dimension != "ram_bytes" else small(ram_bytes=CAPS["ram_bytes"])
    assert (await reserve(sessionmaker, request=exact)).state is S.reserved  # ровно потолок — допустимо


async def test_two_admissions_at_the_boundary_give_exactly_one_grant(sessionmaker, owner_sessionmaker):
    await host(sessionmaker, caps={**CAPS, "ram_bytes": GIB}, metrics={**FREE, "ram_free_bytes": 4 * GIB})

    async def attempt():
        try:
            return await reserve(sessionmaker, request=small())
        except SwarmError as exc:
            return exc

    results = await asyncio.gather(*(attempt() for _ in range(4)))
    granted = [r for r in results if not isinstance(r, SwarmError)]
    waiting = [r for r in results if isinstance(r, SwarmError)]
    assert len(granted) == 1 and all(r.code is ErrorCode.resource_wait for r in waiting)
    assert await lease_rows(owner_sessionmaker) == [("reserved", GIB)]


async def test_stale_or_missing_metrics_close_admission_and_unknown_is_not_zero(sessionmaker, owner_sessionmaker):
    await host(sessionmaker, metrics_max_age_ms=1000)  # запас на загруженную машину: первое резервирование должно успеть до устаревания
    assert (await reserve(sessionmaker)).state is S.reserved
    await asyncio.sleep(1.2)
    await refused(ErrorCode.resource_wait, reserve(sessionmaker))  # метрики старше срока

    async with transaction(sessionmaker) as session:
        await resources.record_metrics(session, **{**FREE, "ram_free_bytes": None})  # RAM не измерена
    await refused(ErrorCode.resource_wait, reserve(sessionmaker))  # неизвестно ≠ свободно

    cpu_free_unknown = {**FREE, "cpu_free_millicores": None}
    async with transaction(sessionmaker) as session:
        await resources.record_metrics(session, **cpu_free_unknown)
    assert (await reserve(sessionmaker)).state is S.reserved  # неизмеренное, но не запрошенное (cpu=0) не мешает
    await refused(ErrorCode.resource_wait, reserve(sessionmaker, request=small(cpu_millicores=100)))

    async with transaction(owner_sessionmaker) as session:  # метка времени «из будущего» тоже не свежая
        await session.execute(text("UPDATE resource_metrics SET measured_at = now() + interval '1 hour'"))
    await refused(ErrorCode.resource_wait, reserve(sessionmaker))


async def test_a_measured_shortage_blocks_even_when_the_plan_has_room(sessionmaker):
    await host(sessionmaker, metrics={**FREE, "ram_free_bytes": 512 * MIB})
    await refused(ErrorCode.resource_wait, reserve(sessionmaker, request=small(ram_bytes=GIB)))
    assert (await reserve(sessionmaker, request=small(ram_bytes=512 * MIB))).state is S.reserved


async def test_the_lifecycle_is_reserved_active_releasing_released_and_each_step_is_guarded(sessionmaker):
    await host(sessionmaker)
    lease = await reserve(sessionmaker)
    lid = lease.resource_lease_id

    async with transaction(sessionmaker) as session:
        await refused(ErrorCode.stale_revision, resources.activate(session, lid, expected_revision="9", physical_ref=PHYSICAL))
    async with transaction(sessionmaker) as session:
        await refused(ErrorCode.validation_error, resources.activate(session, lid, expected_revision="1", physical_ref=""))
        await refused(ErrorCode.validation_error, resources.activate(session, lid, expected_revision="1", physical_ref="sk-" + "a" * 30))
    async with transaction(sessionmaker) as session:
        active = await resources.activate(session, lid, expected_revision="1", physical_ref=PHYSICAL)
    assert active.state is S.active and active.physical_ref == PHYSICAL and active.revision == "2"
    assert active.public_view().physical_ref is None and active.measured_at is not None
    async with transaction(sessionmaker) as session:
        again = await resources.activate(session, lid, expected_revision="2", physical_ref=PHYSICAL)
        assert again.revision == "2"  # повтор той же активации ничего не меняет
        await refused(ErrorCode.state_conflict, resources.activate(session, lid, expected_revision="2", physical_ref="other"))

    async with transaction(sessionmaker) as session:
        renewed = await resources.renew(session, lid)
    assert renewed.revision == "3"

    async with transaction(sessionmaker) as session:
        releasing = await resources.begin_release(session, lid)
        assert releasing.state is S.releasing
        assert (await resources.begin_release(session, lid)).revision == releasing.revision  # повтор без эффекта
    assert (await usage(sessionmaker)).committed.ram_bytes == GIB  # ресурс всё ещё занят: процесс не подтверждён

    ack = uuid.uuid4()
    async with transaction(sessionmaker) as session:
        await refused(ErrorCode.validation_error, resources.confirm_released(session, lid, ack_id=ack, absence_confirmed=False))
        await refused(ErrorCode.validation_error, resources.confirm_released(session, lid, ack_id=ack, absence_confirmed=1))
    assert (await usage(sessionmaker)).committed.ram_bytes == GIB

    async with transaction(sessionmaker) as session:
        done = await resources.confirm_released(session, lid, ack_id=ack, absence_confirmed=True)
    assert done.state is S.released and (await usage(sessionmaker)).committed.ram_bytes == 0
    async with transaction(sessionmaker) as session:
        assert (await resources.confirm_released(session, lid, ack_id=ack, absence_confirmed=True)).revision == done.revision
        await refused(ErrorCode.state_conflict, resources.confirm_released(session, lid, ack_id=uuid.uuid4(), absence_confirmed=True))
        await refused(ErrorCode.state_conflict, resources.renew(session, lid))


async def test_an_active_lease_cannot_jump_to_released_without_releasing_first(sessionmaker):
    await host(sessionmaker)
    lease = await reserve(sessionmaker)
    async with transaction(sessionmaker) as session:
        await refused(
            ErrorCode.state_conflict,
            resources.confirm_released(session, lease.resource_lease_id, ack_id=uuid.uuid4(), absence_confirmed=True),
        )
    assert (await usage(sessionmaker)).committed.ram_bytes == GIB


async def test_an_expired_lease_stays_occupied_as_an_orphan_and_does_not_free_the_pool(sessionmaker, owner_sessionmaker):
    await host(sessionmaker, caps={**CAPS, "ram_bytes": GIB}, lease_ttl_ms=1000)
    lease = await reserve(sessionmaker)
    async with transaction(sessionmaker) as session:
        await resources.activate(session, lease.resource_lease_id, expected_revision="1", physical_ref=PHYSICAL)
    await asyncio.sleep(1.2)

    async with transaction(sessionmaker) as session:
        assert await resources.sweep_expired(session) == 1
    async with transaction(sessionmaker) as session:
        assert await resources.sweep_expired(session) == 0
        orphan = await resources.get_lease(session, lease.resource_lease_id)
        await refused(ErrorCode.state_conflict, resources.renew(session, lease.resource_lease_id))  # сама не оживает
    assert orphan.state is S.orphaned and (await usage(sessionmaker)).committed.ram_bytes == GIB
    async with transaction(sessionmaker) as session:
        await resources.record_metrics(session, **FREE)  # метрики свежие, но пула нет: сирота держит место
    await refused(ErrorCode.resource_wait, reserve(sessionmaker))

    async with transaction(sessionmaker) as session:
        await resources.begin_release(session, lease.resource_lease_id)
        await resources.confirm_released(session, lease.resource_lease_id, ack_id=uuid.uuid4(), absence_confirmed=True)
    assert (await reserve(sessionmaker)).state is S.reserved


async def test_a_reservation_that_was_never_started_cannot_be_activated_after_its_ttl(sessionmaker):
    await host(sessionmaker, lease_ttl_ms=1000)
    lease = await reserve(sessionmaker)
    await asyncio.sleep(1.2)
    async with transaction(sessionmaker) as session:
        await refused(
            ErrorCode.state_conflict,
            resources.activate(session, lease.resource_lease_id, expected_revision="1", physical_ref=PHYSICAL),
        )


async def test_a_shared_base_is_counted_once_while_anything_references_it(sessionmaker):
    await host(sessionmaker)
    base = uuid.uuid4()
    async with transaction(sessionmaker) as session:
        await resources.register_shared_base(session, shared_base_ref=base, ram_bytes=GIB, disk_bytes=0, inodes=0)
        await resources.register_shared_base(session, shared_base_ref=base, ram_bytes=GIB, disk_bytes=0, inodes=0)  # повтор
        await refused(
            ErrorCode.state_conflict,
            resources.register_shared_base(session, shared_base_ref=base, ram_bytes=2 * GIB, disk_bytes=0, inodes=0),
        )
    request = small(ram_bytes=256 * MIB)
    first = await reserve(sessionmaker, request=request, shared_base_ref=base)
    second = await reserve(sessionmaker, kind="browser_context", request=request, shared_base_ref=base)
    assert (await usage(sessionmaker)).committed.ram_bytes == GIB + 2 * 256 * MIB  # база — один раз, не по разу на lease

    for lease in (first, second):
        async with transaction(sessionmaker) as session:
            await resources.begin_release(session, lease.resource_lease_id)
        if lease is first:
            async with transaction(sessionmaker) as session:
                await resources.confirm_released(session, lease.resource_lease_id, ack_id=uuid.uuid4(), absence_confirmed=True)
            assert (await usage(sessionmaker)).committed.ram_bytes == GIB + 256 * MIB  # на базу ещё ссылаются
    async with transaction(sessionmaker) as session:
        await resources.confirm_released(session, second.resource_lease_id, ack_id=uuid.uuid4(), absence_confirmed=True)
    assert (await usage(sessionmaker)).committed.ram_bytes == 0  # последняя ссылка ушла — база свободна


async def test_the_shared_base_counts_against_the_ceiling_only_for_the_first_lease(sessionmaker):
    await host(sessionmaker, caps={**CAPS, "ram_bytes": GIB + 512 * MIB})
    base = uuid.uuid4()
    async with transaction(sessionmaker) as session:
        await resources.register_shared_base(session, shared_base_ref=base, ram_bytes=GIB, disk_bytes=0, inodes=0)
    request = small(ram_bytes=256 * MIB)
    await reserve(sessionmaker, request=request, shared_base_ref=base)  # 1 ГиБ базы + 256 МиБ
    await reserve(sessionmaker, request=request, shared_base_ref=base)  # +256 МиБ = ровно потолок
    await refused(ErrorCode.resource_wait, reserve(sessionmaker, request=request, shared_base_ref=base))
    await refused(ErrorCode.resource_wait, reserve(sessionmaker, request=request))  # другой lease без базы тоже не влезает


async def test_the_database_itself_refuses_resizing_and_illegal_transitions(sessionmaker, owner_sessionmaker):
    await host(sessionmaker)
    lease = await reserve(sessionmaker)
    for statement in (
        "UPDATE resource_leases SET ram_bytes = 1",  # «освободить» ресурс уменьшением объёма
        "UPDATE resource_leases SET state = 'released', released_at = now(), release_ack_id = gen_random_uuid()",
        "UPDATE resource_leases SET kind = 'service_job'",
        "UPDATE resource_leases SET state = 'active'",  # без physical_ref
    ):
        with pytest.raises(DBAPIError):
            async with transaction(owner_sessionmaker) as session:
                await session.execute(text(statement))
    async with transaction(sessionmaker) as session:
        assert (await resources.get_lease(session, lease.resource_lease_id)).state is S.reserved


async def test_released_leases_are_immutable(sessionmaker, owner_sessionmaker):
    await host(sessionmaker)
    lease = await reserve(sessionmaker)
    async with transaction(sessionmaker) as session:
        await resources.begin_release(session, lease.resource_lease_id)
        await resources.confirm_released(session, lease.resource_lease_id, ack_id=uuid.uuid4(), absence_confirmed=True)
    with pytest.raises(DBAPIError):
        async with transaction(owner_sessionmaker) as session:
            await session.execute(text("UPDATE resource_leases SET physical_ref = 'x'"))
    with pytest.raises(DBAPIError):
        async with transaction(owner_sessionmaker) as session:
            await session.execute(text("UPDATE resource_leases SET state = 'active'"))
    assert (await usage(sessionmaker)).committed.ram_bytes == 0


async def test_runtime_cannot_edit_pool_ceilings_directly_without_a_revision(sessionmaker):
    await host(sessionmaker)
    async with transaction(sessionmaker) as session:
        profile = await load_singleton(session, ResourceProfile)
        revision = profile.revision
    with pytest.raises(DBAPIError):
        async with transaction(sessionmaker) as session:
            await session.execute(text("UPDATE resource_profile SET revision = revision - 1"))  # откат ревизии запрещён
    async with transaction(sessionmaker) as session:
        assert (await load_singleton(session, ResourceProfile)).revision == revision
