"""C14 на PostgreSQL: готовность сети — gate, а не флаг. Состояние выводит сервис; смена хоста обнуляет доказательство."""

import asyncio
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import SystemControl
from swarmdeck.core.models.resources import HostContext, ResourceProfile
from swarmdeck.services import readiness, resources, stop, system
from swarmdeck.services.common import load_singleton
from swarmdeck.testing.factories import digest
from swarmdeck.testing.hosts import ALLOW, DENY, ENVIRONMENT, prepare_host, report_for, verify_host
from swarmdeck.wire.c14_readiness import ReadinessState
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def status(sessionmaker):
    async with transaction(sessionmaker) as session:
        return await readiness.evaluate(session)


async def host(sessionmaker, **kw):
    async with transaction(sessionmaker) as session:
        return await prepare_host(session, **kw)


async def declare(sessionmaker, **changes):
    async with transaction(sessionmaker) as session:
        ctx = await load_singleton(session, HostContext)
        return await readiness.declare_host_context(session, expected_revision=str(ctx.revision), **changes)


async def verify(sessionmaker, **overrides):
    async with transaction(sessionmaker) as session:
        return await verify_host(session, **overrides)


async def refused(code, awaitable):
    with pytest.raises(SwarmError) as caught:
        await awaitable
    assert caught.value.code is code, caught.value
    return caught.value


async def test_a_fresh_environment_is_not_ready_and_says_why(sessionmaker):
    result = await status(sessionmaker)
    assert result.valid is False and result.readiness is None
    assert result.reasons[0] == "no_record" and "context_undeclared" in result.reasons

    async with transaction(sessionmaker) as session:
        await refused(ErrorCode.network_not_ready, readiness.require_ready(session))


async def test_a_verified_host_is_ready_and_the_snapshot_shows_the_proof(sessionmaker):
    record = await host(sessionmaker)
    assert record.state is ReadinessState.ready and record.environment == ENVIRONMENT
    result = await status(sessionmaker)
    assert result.valid and result.reasons == () and result.readiness.readiness_id == record.readiness_id

    async with transaction(sessionmaker) as session:
        snapshot = await stop.get_system_snapshot(session)
    assert snapshot.readiness_id == record.readiness_id and snapshot.dispatch_ready is False  # флаг OPS/SEC ещё не выдан


async def test_the_dispatch_flag_alone_is_not_readiness(sessionmaker):
    async with transaction(sessionmaker) as session:
        control = await system.get_system_control(session)
        await system.set_dispatch_ready(session, expected_revision=control.revision, ready=True)
        snapshot = await stop.get_system_snapshot(session)
    assert snapshot.dispatch_ready is False and snapshot.readiness_id is None  # старый флаг без доказательства не считается

    await host(sessionmaker)
    async with transaction(sessionmaker) as session:
        snapshot = await stop.get_system_snapshot(session)
    assert snapshot.dispatch_ready is True and snapshot.readiness_id is not None


async def test_the_sender_cannot_assert_ready_the_service_derives_the_state(sessionmaker):
    await host(sessionmaker, verify=False)
    async with transaction(sessionmaker) as session:
        ctx = await load_singleton(session, HostContext)
        control = await load_singleton(session, SystemControl)
        profile = await load_singleton(session, ResourceProfile)
        base = report_for(ctx, control, profile)
        await refused(ErrorCode.validation_error, readiness.record_readiness(session, {**base, "state": "ready"}))
        failed = await readiness.record_readiness(session, {**base, "ipv4": "failed"})
    assert failed.state is ReadinessState.not_ready and "ipv4_unverified" in failed.limitations
    assert (await status(sessionmaker)).valid is False


async def test_missing_or_unverified_ipv6_is_not_ready_but_disabled_verified_is(sessionmaker):
    await host(sessionmaker, verify=False)
    assert (await verify(sessionmaker, ipv6="failed")).state is ReadinessState.not_ready
    assert (await verify(sessionmaker, ipv6="verified")).state is ReadinessState.ready
    assert (await verify(sessionmaker, ipv6="disabled_verified")).state is ReadinessState.ready
    assert (await verify(sessionmaker, ipv6="failed")).state is ReadinessState.not_ready
    assert "ipv6_unverified" in (await status(sessionmaker)).reasons  # последняя запись главнее предыдущих


@pytest.mark.parametrize(
    ("flow_results", "reason"),
    [
        ([], "flow_unverified:api-postgres"),  # обязательный поток не проверен
        (
            [{"flow_id": "api-postgres", "result": "allow_verified"}],  # запрещающий поток не проверен
            "flow_unverified:sandbox-internet",
        ),
        (
            [
                {"flow_id": "api-postgres", "result": "deny_verified"},  # разрешённый поток закрыт
                {"flow_id": "sandbox-internet", "result": "deny_verified"},
            ],
            "flow_unverified:api-postgres",
        ),
        (
            [
                {"flow_id": "api-postgres", "result": "allow_verified"},
                {"flow_id": "sandbox-internet", "result": "allow_verified"},  # запрет оказался открытым
            ],
            "flow_unverified:sandbox-internet",
        ),
        (
            [
                {"flow_id": "api-postgres", "result": "allow_verified"},
                {"flow_id": "sandbox-internet", "result": "deny_verified"},
                {"flow_id": "extra-probe", "result": "failed"},  # даже лишняя неудачная проверка роняет готовность
            ],
            "flow_failed:extra-probe",
        ),
    ],
)
async def test_every_required_flow_must_be_verified_in_the_declared_direction(sessionmaker, flow_results, reason):
    await host(sessionmaker, verify=False)
    flows = [{**item, "evidence_id": str(uuid.uuid4())} for item in flow_results]
    record = await verify(sessionmaker, flow_results=flows)
    assert record.state is ReadinessState.not_ready and reason in record.limitations
    assert reason in (await status(sessionmaker)).reasons


async def test_without_required_flows_nothing_is_ready(sessionmaker):
    await host(sessionmaker, verify=False)
    await declare(sessionmaker, required_flows=[])
    record = await verify(sessionmaker)
    assert record.state is ReadinessState.not_ready and "no_required_flows" in record.limitations


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"boot_id": uuid.UUID(int=0xB008)}, "boot_changed"),
        ({"network_generation": 2}, "generation_changed"),
        ({"policy_digest": digest("other-policy")}, "policy_changed"),
        ({"docker_backend": "iptables"}, "backend_changed"),
        ({"environment": "vps"}, "environment_changed"),  # доказательство тестового окружения не переносится на VPS
    ],
)
async def test_a_changed_host_invalidates_the_old_proof_even_though_it_looked_ready(sessionmaker, change, reason):
    record = await host(sessionmaker)
    assert (await status(sessionmaker)).valid
    await declare(sessionmaker, **change)
    result = await status(sessionmaker)
    assert result.valid is False and reason in result.reasons
    assert result.readiness.state is ReadinessState.ready  # прежний флаг «ready» ничего не решает
    assert result.readiness.readiness_id == record.readiness_id

    fresh = await verify(sessionmaker)  # новая проверка по новому контексту снова даёт готовность
    assert fresh.state is ReadinessState.ready and (await status(sessionmaker)).valid


async def test_a_restore_epoch_or_profile_change_invalidates_the_proof(sessionmaker, owner_sessionmaker):
    await host(sessionmaker)
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE system_control SET restore_epoch = restore_epoch + 1, revision = revision + 1"))
    assert "restore_epoch_changed" in (await status(sessionmaker)).reasons

    await verify(sessionmaker, restore_epoch="1")
    assert (await status(sessionmaker)).valid
    async with transaction(sessionmaker) as session:
        profile = await load_singleton(session, ResourceProfile)
        await resources.configure_profile(
            session,
            expected_revision=str(profile.revision),
            caps={"ram_bytes": 2**33, "cpu_millicores": 1, "pids": 1, "disk_bytes": 1, "inodes": 1},
            executor={"ram_bytes": 1, "cpu_millicores": 0, "pids": 0, "disk_bytes": 0, "inodes": 0},
        )
    assert "profile_changed" in (await status(sessionmaker)).reasons


async def test_the_proof_expires_with_its_ttl(sessionmaker):
    await host(sessionmaker, readiness_ttl_ms=1000)
    assert (await status(sessionmaker)).valid
    await asyncio.sleep(1.2)
    result = await status(sessionmaker)
    assert result.valid is False and "expired" in result.reasons


async def test_the_latest_record_wins_so_a_failure_closes_the_gate_at_once(sessionmaker):
    await host(sessionmaker)
    assert (await status(sessionmaker)).valid
    await verify(sessionmaker, ipv4="failed")
    assert (await status(sessionmaker)).valid is False
    await verify(sessionmaker)
    assert (await status(sessionmaker)).valid


async def test_events_are_emitted_only_when_validity_flips(sessionmaker, recorded_events):
    await host(sessionmaker, verify=False)
    recorded_events.clear()
    await verify(sessionmaker)  # недействительно → действительно
    assert [e.event_type for e in recorded_events] == ["system.changed"]
    assert recorded_events[0].entity_type == "system" and recorded_events[0].payload == {"invalidate": True, "reason": "changed"}

    recorded_events.clear()
    await verify(sessionmaker)  # без изменения
    assert recorded_events == []
    await verify(sessionmaker, ipv4="failed")  # действительно → недействительно
    assert len(recorded_events) == 1


async def test_host_context_changes_are_versioned_monotonic_and_validated(sessionmaker, recorded_events):
    async with transaction(sessionmaker) as session:
        ctx = await load_singleton(session, HostContext)
        await refused(
            ErrorCode.stale_revision,
            readiness.declare_host_context(session, expected_revision="99", environment="test"),
        )
    await declare(sessionmaker, network_generation=5)
    bad = [
        {"network_generation": 4},  # поколение не откатывается
        {"network_generation": True},
        {"policy_digest": "sha256:short"},
        {"docker_backend": "pf"},
        {"environment": "Bad Env"},
        {"readiness_ttl_ms": 10},
        {"required_flows": [ALLOW, ALLOW]},
        {"required_flows": [{"flow_id": "x"}]},
        {"boot_id": "nope"},
    ]
    for change in bad:
        async with transaction(sessionmaker) as session:
            ctx = await readiness.get_host_context(session)
            await refused(
                ErrorCode.validation_error,
                readiness.declare_host_context(session, expected_revision=ctx.revision, **change),
            )
    async with transaction(sessionmaker) as session:
        before = await readiness.get_host_context(session)
        same = await readiness.declare_host_context(session, expected_revision=before.revision, network_generation=5)
    assert same.revision == before.revision  # ничего не менялось — ревизия и события те же

    changed = await declare(sessionmaker, required_flows=[DENY, ALLOW])
    assert changed.revision != before.revision
    assert [flow.flow_id for flow in changed.required_flows] == [DENY.flow_id, ALLOW.flow_id]


async def test_secret_like_limitations_are_refused_before_storage(sessionmaker, owner_sessionmaker):
    await host(sessionmaker, verify=False)
    await refused(
        ErrorCode.validation_error,
        verify(sessionmaker, limitations=["token sk-" + "a" * 30]),
    )
    async with transaction(owner_sessionmaker) as session:
        assert (await session.execute(text("SELECT count(*) FROM network_readiness"))).scalar_one() == 0


async def test_readiness_rows_are_immutable_and_runtime_cannot_delete_them(sessionmaker, owner_sessionmaker):
    record = await host(sessionmaker)
    with pytest.raises(DBAPIError):
        async with transaction(owner_sessionmaker) as session:
            await session.execute(
                text("UPDATE network_readiness SET state = 'ready', ipv4 = 'verified' WHERE readiness_id = :id"),
                {"id": record.readiness_id},
            )
    with pytest.raises(DBAPIError):
        async with transaction(sessionmaker) as session:
            await session.execute(text("DELETE FROM network_readiness"))


async def test_changing_a_flows_destination_under_the_same_id_invalidates_the_proof(sessionmaker):
    await host(sessionmaker)
    assert (await status(sessionmaker)).valid
    moved = ALLOW.model_copy(update={"destination_ref": "postgres-replica", "port": 5433})  # тот же flow_id и решение
    await declare(sessionmaker, required_flows=[moved, DENY])
    result = await status(sessionmaker)
    assert result.valid is False and "flows_changed" in result.reasons

    assert (await verify(sessionmaker)).state is ReadinessState.ready  # проверка нового набора потоков
    assert (await status(sessionmaker)).valid


async def test_flow_order_does_not_change_the_proof(sessionmaker):
    await host(sessionmaker)
    await declare(sessionmaker, required_flows=[DENY, ALLOW])  # тот же набор в другом порядке
    assert (await status(sessionmaker)).valid


async def test_direct_edits_of_host_or_pool_configuration_must_raise_the_revision(sessionmaker, owner_sessionmaker):
    await host(sessionmaker)
    for statement in (
        "UPDATE resource_profile SET ram_bytes = ram_bytes + 1",  # потолки без новой ревизии
        "UPDATE resource_profile SET configured = false",
        "UPDATE host_context SET network_generation = network_generation + 1",
        "UPDATE host_context SET required_flows = '[]'::jsonb",
    ):
        with pytest.raises(DBAPIError):
            async with transaction(owner_sessionmaker) as session:
                await session.execute(text(statement))
    async with transaction(owner_sessionmaker) as session:  # с ростом ревизии то же допустимо
        await session.execute(text("UPDATE resource_profile SET ram_bytes = ram_bytes + 1, revision = revision + 1"))
    assert "profile_changed" in (await status(sessionmaker)).reasons


async def test_records_are_ordered_by_a_monotonic_sequence_not_by_chance(sessionmaker, owner_sessionmaker):
    await host(sessionmaker)
    first = await verify(sessionmaker)
    second = await verify(sessionmaker, ipv4="failed")
    async with transaction(owner_sessionmaker) as session:
        seqs = dict(
            (await session.execute(text("SELECT readiness_id::text, seq FROM network_readiness"))).all()
        )
    assert seqs[second.readiness_id] > seqs[first.readiness_id]
    assert (await status(sessionmaker)).readiness.readiness_id == second.readiness_id
