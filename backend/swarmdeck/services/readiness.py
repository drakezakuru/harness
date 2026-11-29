"""C14: готовность сети — gate допуска, а не файрвол.

Проверяющий (01/11) сообщает факты; состояние, время проверки и срок назначает сервис. Запись действует, только пока
совпадает с тем, что ожидается от хоста СЕЙЧАС (`host_context`), с `restore_epoch` и ревизией ресурсного профиля:
смена boot, поколения сети, политики, восстановление или правка профиля обнуляют старое доказательство, как бы ни
выглядел его прежний флаг. Необъявленный хост, пустой набор обязательных потоков и чужая среда — не готовы.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import assert_no_secrets
from swarmdeck.core.models.core import SystemControl
from swarmdeck.core.models.resources import HostContext, NetworkReadinessRow, ResourceProfile
from swarmdeck.services import events
from swarmdeck.services.common import (
    database_errors,
    db_now,
    invalid,
    load_singleton,
    revision_of,
    uuid_of,
)
from swarmdeck.wire.c08_outbox import EntityType, EventType
from swarmdeck.wire.c14_readiness import (
    EXPECTED_OUTCOME,
    MAX_FLOWS,
    DockerBackend,
    FlowDecision,
    FlowOutcome,
    FlowResult,
    FlowSpec,
    Name,
    NetworkReadiness,
    ReadinessReport,
    ReadinessState,
)
from swarmdeck.wire.canonical import canonical_json
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard, error_from_validation
from swarmdeck.wire.types import Digest, format_time, int_to_rev

_UNSET: Any = object()
_NAME = TypeAdapter(Name)
_DIGEST = TypeAdapter(Digest)
_FLOWS = TypeAdapter(list[FlowSpec])
_V6_OK = {"verified", "disabled_verified"}
_MAX_LIMITATIONS = 24


@dataclass(frozen=True)
class ReadinessStatus:
    valid: bool
    readiness: NetworkReadiness | None
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class HostContextView:
    revision: str
    environment: str
    boot_id: str | None
    network_generation: str
    policy_digest: str | None
    docker_backend: str | None
    required_flows: tuple[FlowSpec, ...]
    readiness_ttl_ms: int


def _view(ctx: HostContext) -> HostContextView:
    return HostContextView(
        revision=int_to_rev(ctx.revision),
        environment=ctx.environment,
        boot_id=None if ctx.boot_id is None else str(ctx.boot_id),
        network_generation=int_to_rev(ctx.network_generation),
        policy_digest=ctx.policy_digest,
        docker_backend=ctx.docker_backend,
        required_flows=tuple(_FLOWS.validate_python(ctx.required_flows)),
        readiness_ttl_ms=ctx.readiness_ttl_ms,
    )


def _dto(row: NetworkReadinessRow) -> NetworkReadiness:
    return NetworkReadiness(
        readiness_id=str(row.readiness_id),
        revision="1",  # запись неизменяема
        boot_id=str(row.boot_id),
        restore_epoch=int_to_rev(row.restore_epoch),
        network_generation=int_to_rev(row.network_generation),
        policy_digest=row.policy_digest,
        docker_backend=DockerBackend(row.docker_backend),
        resource_profile_revision=int_to_rev(row.resource_profile_revision),
        ipv4=row.ipv4,  # type: ignore[arg-type]
        ipv6=row.ipv6,  # type: ignore[arg-type]
        flow_results=[FlowResult.model_validate(item) for item in row.flow_results],
        verified_at=format_time(row.verified_at),
        expires_at=format_time(row.expires_at),
        state=ReadinessState(row.state),
        limitations=list(row.limitations),
        environment=row.environment,
    )


def flows_digest(flows: Sequence[Mapping[str, Any]]) -> str:
    """Отпечаток ПОЛНОГО набора обязательных потоков (назначение, порт, транспорт…): доказательство привязано к нему."""
    ordered = sorted((dict(flow) for flow in flows), key=lambda flow: str(flow["flow_id"]))
    return "sha256:" + hashlib.sha256(canonical_json(ordered)).hexdigest()


def _context_reasons(ctx: HostContext) -> list[str]:
    reasons: list[str] = []
    if ctx.environment == "unset" or ctx.boot_id is None or ctx.policy_digest is None or ctx.docker_backend is None:
        reasons.append("context_undeclared")
    if not ctx.required_flows:
        reasons.append("no_required_flows")
    return reasons


def _fact_reasons(
    *, ipv4: str, ipv6: str, flow_results: Sequence[Mapping[str, Any]], required: Sequence[Mapping[str, Any]]
) -> list[str]:
    reasons: list[str] = []
    if ipv4 != "verified":
        reasons.append("ipv4_unverified")
    if ipv6 not in _V6_OK:
        reasons.append("ipv6_unverified")  # непроверенный IPv6 — не «отключён»
    by_id = {item["flow_id"]: item["result"] for item in flow_results}
    reasons.extend(f"flow_failed:{flow_id}" for flow_id, result in sorted(by_id.items()) if result == FlowOutcome.failed)
    for spec in required:
        if by_id.get(spec["flow_id"]) != EXPECTED_OUTCOME[FlowDecision(spec["decision"])].value:
            reasons.append(f"flow_unverified:{spec['flow_id']}")
    return reasons


def _match_reasons(
    *,
    environment: str,
    boot_id: uuid.UUID,
    network_generation: int,
    policy_digest: str,
    docker_backend: str,
    restore_epoch: int,
    profile_revision: int,
    flows: str,
    ctx: HostContext,
    control: SystemControl,
    profile: ResourceProfile,
) -> list[str]:
    reasons: list[str] = []
    if flows != flows_digest(ctx.required_flows):
        reasons.append("flows_changed")  # тот же flow_id мог получить другое назначение или порт
    if environment != ctx.environment:
        reasons.append("environment_changed")
    if boot_id != ctx.boot_id:
        reasons.append("boot_changed")
    if network_generation != ctx.network_generation:
        reasons.append("generation_changed")
    if policy_digest != ctx.policy_digest:
        reasons.append("policy_changed")
    if docker_backend != ctx.docker_backend:
        reasons.append("backend_changed")
    if restore_epoch != control.restore_epoch:
        reasons.append("restore_epoch_changed")
    if profile_revision != profile.revision:
        reasons.append("profile_changed")
    return reasons


async def _latest(session: AsyncSession) -> NetworkReadinessRow | None:
    return await session.scalar(
        select(NetworkReadinessRow)
        .order_by(NetworkReadinessRow.verified_at.desc(), NetworkReadinessRow.seq.desc())
        .limit(1)
    )


async def _status(
    session: AsyncSession, control: SystemControl, ctx: HostContext, profile: ResourceProfile
) -> ReadinessStatus:
    reasons = _context_reasons(ctx)
    row = await _latest(session)
    if row is None:
        return ReadinessStatus(False, None, tuple(["no_record", *reasons]))
    if row.expires_at <= await db_now(session):
        reasons.append("expired")
    if row.state != ReadinessState.ready.value:
        reasons.append("not_ready_state")
    reasons += _match_reasons(
        environment=row.environment,
        boot_id=row.boot_id,
        network_generation=row.network_generation,
        policy_digest=row.policy_digest,
        docker_backend=row.docker_backend,
        restore_epoch=row.restore_epoch,
        profile_revision=row.resource_profile_revision,
        flows=row.flows_digest,
        ctx=ctx,
        control=control,
        profile=profile,
    )
    # потоки и IP-семейства проверяются заново против ТЕКУЩЕГО набора обязательных потоков
    reasons += _fact_reasons(
        ipv4=row.ipv4, ipv6=row.ipv6, flow_results=row.flow_results, required=ctx.required_flows
    )
    return ReadinessStatus(not reasons, _dto(row), tuple(dict.fromkeys(reasons)))


@database_errors
async def evaluate(session: AsyncSession, *, lock: bool = False) -> ReadinessStatus:
    """Действует ли готовность сейчас. `lock=True` — как gate запуска: ожидание хоста и пул ресурсов не меняются до commit.

    Порядок блокировок: system_control → host_context → resource_profile.
    """
    control = await load_singleton(session, SystemControl, lock="share" if lock else None)
    ctx = await load_singleton(session, HostContext, lock="share" if lock else None)
    profile = await load_singleton(session, ResourceProfile, lock="update" if lock else None)
    return await _status(session, control, ctx, profile)


async def require_ready(session: AsyncSession, *, lock: bool = False) -> NetworkReadiness:
    status = await evaluate(session, lock=lock)
    if not status.valid or status.readiness is None:
        raise SwarmError(ErrorCode.network_not_ready)
    return status.readiness


@database_errors
async def get_host_context(session: AsyncSession) -> HostContextView:
    return _view(await load_singleton(session, HostContext))


async def _emit_system_changed(session: AsyncSession, control: SystemControl) -> None:
    await events.emit(
        session,
        events.DomainEvent(
            event_type=EventType.system_changed.value,
            entity_type=EntityType.system.value,
            entity_id=control.system_id,
            entity_revision=control.revision,
            correlation_id=uuid.uuid4(),
            payload={"invalidate": True, "reason": "changed"},
        ),
    )


def _validated[T](adapter: TypeAdapter[T], value: Any) -> T:
    try:
        return adapter.validate_python(value)
    except ValidationError as exc:
        raise error_from_validation(exc) from exc


@database_errors
async def declare_host_context(
    session: AsyncSession,
    *,
    expected_revision: str,
    environment: str = _UNSET,
    boot_id: uuid.UUID | str = _UNSET,
    network_generation: int = _UNSET,
    policy_digest: str = _UNSET,
    docker_backend: str = _UNSET,
    required_flows: Sequence[FlowSpec | Mapping[str, Any]] = _UNSET,
    readiness_ttl_ms: int = _UNSET,
) -> HostContextView:
    """Хост (hostctl/actuator) объявляет ожидаемое состояние. Любая смена обнуляет прежние доказательства."""
    ctx = await load_singleton(session, HostContext, lock="update")
    expected = revision_of(expected_revision)
    if ctx.revision != expected:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(ctx.revision))

    updates: dict[str, Any] = {}
    if environment is not _UNSET:
        updates["environment"] = _validated(_NAME, environment)
    if boot_id is not _UNSET:
        updates["boot_id"] = uuid_of(boot_id)
    if network_generation is not _UNSET:
        if type(network_generation) is not int or network_generation < ctx.network_generation:
            raise invalid()  # поколение только растёт: откат дал бы старому доказательству снова совпасть
        updates["network_generation"] = network_generation
    if policy_digest is not _UNSET:
        updates["policy_digest"] = _validated(_DIGEST, policy_digest)
    if docker_backend is not _UNSET:
        try:
            updates["docker_backend"] = DockerBackend(docker_backend).value
        except ValueError as exc:
            raise invalid() from exc
    if required_flows is not _UNSET:
        flows = _validated(_FLOWS, [f.model_dump(mode="json") if isinstance(f, FlowSpec) else f for f in required_flows])
        ids = [flow.flow_id for flow in flows]
        if len(ids) != len(set(ids)) or len(ids) > MAX_FLOWS:
            raise invalid()
        updates["required_flows"] = [flow.model_dump(mode="json") for flow in flows]
    if readiness_ttl_ms is not _UNSET:
        if type(readiness_ttl_ms) is not int or not 1000 <= readiness_ttl_ms <= 300_000:
            raise invalid()
        updates["readiness_ttl_ms"] = readiness_ttl_ms

    changed = {key: value for key, value in updates.items() if getattr(ctx, key) != value}
    if changed:
        for key, value in changed.items():
            setattr(ctx, key, value)
        ctx.revision += 1
        ctx.updated_at = await db_now(session)
        await session.flush()
        control = await load_singleton(session, SystemControl, lock="share")
        await _emit_system_changed(session, control)
    return _view(ctx)


@database_errors
async def record_readiness(session: AsyncSession, report: ReadinessReport | Mapping[str, Any]) -> NetworkReadiness:
    """Принять отчёт проверяющего. Состояние `ready` выводится из фактов и ожиданий хоста; отправитель его не задаёт."""
    if not isinstance(report, ReadinessReport):
        try:
            report = ReadinessReport.model_validate(report)
        except ValidationError as exc:
            raise error_from_validation(exc) from exc
    try:
        assert_no_secrets(report.limitations)
    except GuardViolation as violation:
        raise error_from_guard(violation) from None

    control = await load_singleton(session, SystemControl, lock="share")
    ctx = await load_singleton(session, HostContext, lock="update")  # записи идут по одной: «последняя главнее» однозначно
    profile = await load_singleton(session, ResourceProfile)
    before = await _status(session, control, ctx, profile)

    flow_results = [flow.model_dump(mode="json") for flow in report.flow_results]
    current_flows = flows_digest(ctx.required_flows)  # проверяющий проверял набор потоков, который знает хост сейчас
    reasons = _context_reasons(ctx)
    reasons += _match_reasons(
        environment=report.environment,
        boot_id=uuid_of(report.boot_id),
        network_generation=int(report.network_generation),
        policy_digest=report.policy_digest,
        docker_backend=report.docker_backend.value,
        restore_epoch=int(report.restore_epoch),
        profile_revision=int(report.resource_profile_revision),
        flows=current_flows,
        ctx=ctx,
        control=control,
        profile=profile,
    )
    reasons += _fact_reasons(
        ipv4=report.ipv4.value, ipv6=report.ipv6.value, flow_results=flow_results, required=ctx.required_flows
    )
    reasons = list(dict.fromkeys(reasons))
    state = ReadinessState.not_ready if reasons else ReadinessState.ready
    now = await db_now(session)
    row = NetworkReadinessRow(
        readiness_id=uuid.uuid4(),
        flows_digest=current_flows,
        environment=report.environment,
        boot_id=uuid_of(report.boot_id),
        restore_epoch=int(report.restore_epoch),
        network_generation=int(report.network_generation),
        policy_digest=report.policy_digest,
        docker_backend=report.docker_backend.value,
        resource_profile_revision=int(report.resource_profile_revision),
        ipv4=report.ipv4.value,
        ipv6=report.ipv6.value,
        flow_results=flow_results,
        verified_at=now,
        expires_at=now + timedelta(milliseconds=ctx.readiness_ttl_ms),
        state=state.value,
        limitations=list(dict.fromkeys([*reasons, *report.limitations]))[:_MAX_LIMITATIONS],
    )
    session.add(row)
    await session.flush()
    if before.valid != (state is ReadinessState.ready):
        await _emit_system_changed(session, control)
    return _dto(row)
