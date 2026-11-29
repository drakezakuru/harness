"""C12: ресурсные lease'ы и атомарный допуск по потолкам пула.

Допуск идёт под блокировкой `resource_profile` (одиночка), поэтому два запроса у границы дают один grant. В сумму входят
все lease'ы, кроме `released`: `reserved`, `active`, `releasing` и `orphaned` занимают ресурс. Общая база (`shared_base`)
считается один раз, пока на неё ссылается хотя бы один живой lease. Истечение срока, OOM и ошибка lease не освобождают:
`released` ставится только по подтверждению отсутствия процесса вместе с durable ack (→ 16). Метрики старше
`metrics_max_age_ms` или неизвестные (NULL) допуск закрывают — «неизвестно» не равно «свободно».

Порядок блокировок: system_control → задачи → host_context → resource_profile → resource_metrics → resource_leases.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import assert_no_secrets
from swarmdeck.core.models.resources import (
    ResourceLeaseRow,
    ResourceMetrics,
    ResourceProfile,
    ResourceSharedBase,
)
from swarmdeck.services.common import (
    database_errors,
    db_now,
    invalid,
    load_singleton,
    revision_of,
    uuid_of,
)
from swarmdeck.wire.c12_resource import (
    OCCUPYING_STATES,
    ResourceKind,
    ResourceLease,
    ResourceLeaseState,
    ResourceRequest,
    ResourceTotals,
    ResourceUsage,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard, error_from_validation
from swarmdeck.wire.types import format_time, int_to_rev, text_max

log = logging.getLogger("swarmdeck.resources")

_DIMENSIONS = ("ram_bytes", "cpu_millicores", "pids", "disk_bytes", "inodes")
# имя измерения запроса → столбец измеренного остатка
_FREE_COLUMN = {
    "ram_bytes": "ram_free_bytes",
    "cpu_millicores": "cpu_free_millicores",
    "pids": "pids_free",
    "disk_bytes": "disk_free_bytes",
    "inodes": "inodes_free",
}
_OCCUPYING = tuple(state.value for state in OCCUPYING_STATES)
_PHYSICAL_REF = TypeAdapter(text_max(512))
_RETRY_AFTER_MS = 2000
_FUTURE_SKEW = timedelta(seconds=1)


def _wait(reason: str) -> SwarmError:
    """Отказ допуска: причина — в журнале сервиса, агенту и владельцу — только `resource_wait`."""
    log.info("допуск ресурса отложен: %s", reason)
    return SwarmError(ErrorCode.resource_wait, retry_after_ms=_RETRY_AFTER_MS)


def _dto(row: ResourceLeaseRow) -> ResourceLease:
    return ResourceLease(
        resource_lease_id=str(row.resource_lease_id),
        revision=int_to_rev(row.revision),
        task_id=None if row.task_id is None else str(row.task_id),
        run_id=None if row.run_id is None else str(row.run_id),
        kind=ResourceKind(row.kind),
        profile_revision=int_to_rev(row.profile_revision),
        state=ResourceLeaseState(row.state),
        ram_bytes=row.ram_bytes,
        cpu_millicores=row.cpu_millicores,
        pids=row.pids,
        disk_bytes=row.disk_bytes,
        inodes=row.inodes,
        shared_base_ref=None if row.shared_base_ref is None else str(row.shared_base_ref),
        physical_ref=row.physical_ref,
        expires_at=format_time(row.expires_at),
        measured_at=None if row.measured_at is None else format_time(row.measured_at),
    )


def _request(value: ResourceRequest | Mapping[str, Any]) -> ResourceRequest:
    if isinstance(value, ResourceRequest):
        return value
    try:
        return ResourceRequest.model_validate(value)
    except ValidationError as exc:
        raise error_from_validation(exc) from exc


async def _lock_lease(session: AsyncSession, lease_id: uuid.UUID | str) -> ResourceLeaseRow:
    row = await session.scalar(
        select(ResourceLeaseRow)
        .where(ResourceLeaseRow.resource_lease_id == uuid_of(lease_id))
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return row


def _check_revision(row: ResourceLeaseRow, expected_revision: str | None) -> None:
    if expected_revision is not None and row.revision != revision_of(expected_revision):
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(row.revision))


async def _committed(session: AsyncSession) -> tuple[dict[str, int], set[uuid.UUID]]:
    """Сумма личных объёмов живых lease'ов + множество общих баз, на которые они ссылаются."""
    sums = await session.execute(
        select(*[func.coalesce(func.sum(getattr(ResourceLeaseRow, dim)), 0) for dim in _DIMENSIONS]).where(
            ResourceLeaseRow.state.in_(_OCCUPYING)
        )
    )
    totals = dict(zip(_DIMENSIONS, (int(v) for v in sums.one()), strict=True))
    bases = set(
        await session.scalars(
            select(ResourceLeaseRow.shared_base_ref)
            .where(ResourceLeaseRow.state.in_(_OCCUPYING), ResourceLeaseRow.shared_base_ref.is_not(None))
            .distinct()
        )
    )
    return totals, bases


async def _base_amounts(session: AsyncSession, refs: set[uuid.UUID]) -> dict[str, int]:
    amounts = dict.fromkeys(_DIMENSIONS, 0)
    if refs:
        for base in await session.scalars(
            select(ResourceSharedBase).where(ResourceSharedBase.shared_base_ref.in_(refs))
        ):
            amounts["ram_bytes"] += base.ram_bytes
            amounts["disk_bytes"] += base.disk_bytes
            amounts["inodes"] += base.inodes
    return amounts


def _totals(values: Mapping[str, int]) -> ResourceTotals:
    return ResourceTotals(**{dim: int(values[dim]) for dim in _DIMENSIONS})


def _caps(profile: ResourceProfile) -> dict[str, int]:
    return {dim: int(getattr(profile, dim)) for dim in _DIMENSIONS}


# ---- профиль, метрики, общие базы -----------------------------------------------------------------


@database_errors
async def configure_profile(
    session: AsyncSession,
    *,
    expected_revision: str,
    caps: ResourceRequest | Mapping[str, Any],
    executor: ResourceRequest | Mapping[str, Any],
    metrics_max_age_ms: int | None = None,
    lease_ttl_ms: int | None = None,
) -> str:
    """Задать потолки пула и размер executor по умолчанию; ревизия растёт, а значит, прежняя готовность сети недействительна."""
    profile = await load_singleton(session, ResourceProfile, lock="update")
    if profile.revision != revision_of(expected_revision):
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(profile.revision))
    pool, sizing = _request(caps), _request(executor)
    if pool.ram_bytes < 1 or sizing.ram_bytes < 1:
        raise invalid()
    if metrics_max_age_ms is not None and (type(metrics_max_age_ms) is not int or not 100 <= metrics_max_age_ms <= 600_000):
        raise invalid()
    if lease_ttl_ms is not None and (type(lease_ttl_ms) is not int or not 1000 <= lease_ttl_ms <= 3_600_000):
        raise invalid()
    for dim in _DIMENSIONS:
        setattr(profile, dim, getattr(pool, dim))
        setattr(profile, f"executor_{dim}", getattr(sizing, dim))
    if metrics_max_age_ms is not None:
        profile.metrics_max_age_ms = metrics_max_age_ms
    if lease_ttl_ms is not None:
        profile.lease_ttl_ms = lease_ttl_ms
    profile.configured = True
    profile.revision += 1
    profile.updated_at = await db_now(session)
    await session.flush()
    return int_to_rev(profile.revision)


@database_errors
async def record_metrics(
    session: AsyncSession,
    *,
    ram_free_bytes: int | None = None,
    cpu_free_millicores: int | None = None,
    pids_free: int | None = None,
    disk_free_bytes: int | None = None,
    inodes_free: int | None = None,
) -> None:
    """Измерения хоста (доверенный источник). Время ставит база; `None` — «не измерено», а не ноль и не «свободно»."""
    values = {
        "ram_free_bytes": ram_free_bytes,
        "cpu_free_millicores": cpu_free_millicores,
        "pids_free": pids_free,
        "disk_free_bytes": disk_free_bytes,
        "inodes_free": inodes_free,
    }
    for value in values.values():
        if value is not None and (type(value) is not int or value < 0):
            raise invalid()
    metrics = await load_singleton(session, ResourceMetrics, lock="update")
    for column, value in values.items():
        setattr(metrics, column, value)
    metrics.measured_at = await db_now(session)
    await session.flush()


@database_errors
async def register_shared_base(
    session: AsyncSession, *, shared_base_ref: uuid.UUID | str, ram_bytes: int, disk_bytes: int, inodes: int
) -> None:
    """Общая база (например, образ браузера): её объём считается один раз на все lease'ы, которые на неё ссылаются."""
    ref = uuid_of(shared_base_ref)
    for value in (ram_bytes, disk_bytes, inodes):
        if type(value) is not int or value < 0:
            raise invalid()
    existing = await session.get(ResourceSharedBase, ref)
    if existing is None:
        session.add(ResourceSharedBase(shared_base_ref=ref, ram_bytes=ram_bytes, disk_bytes=disk_bytes, inodes=inodes))
        await session.flush()
    elif (existing.ram_bytes, existing.disk_bytes, existing.inodes) != (ram_bytes, disk_bytes, inodes):
        raise SwarmError(ErrorCode.state_conflict)  # объём общей базы задним числом не меняется


# ---- допуск ---------------------------------------------------------------------------------------


@database_errors
async def reserve(
    session: AsyncSession,
    *,
    kind: ResourceKind | str,
    request: ResourceRequest | Mapping[str, Any] | None = None,
    task_id: uuid.UUID | str | None = None,
    run_id: uuid.UUID | str | None = None,
    shared_base_ref: uuid.UUID | str | None = None,
) -> ResourceLease:
    """Атомарный допуск. Либо lease `reserved` (ресурс занят с этого момента), либо `resource_wait` без следов.

    Для `executor` без явного запроса берётся размер из профиля. Строка lease добавляется в сессию без flush: вызывающий
    может создать связанный run в той же транзакции.
    """
    try:
        resource_kind = ResourceKind(kind)
    except ValueError as exc:
        raise invalid() from exc
    task_uuid = None if task_id is None else uuid_of(task_id)
    run_uuid = None if run_id is None else uuid_of(run_id)
    base_ref = None if shared_base_ref is None else uuid_of(shared_base_ref)

    await session.flush()  # свои незавершённые lease'ы этой транзакции тоже входят в сумму
    profile = await load_singleton(session, ResourceProfile, lock="update")
    metrics = await load_singleton(session, ResourceMetrics, lock="share")
    now = await db_now(session)
    if not profile.configured:
        raise _wait("профиль пула не настроен")

    if request is None:
        if resource_kind is not ResourceKind.executor:
            raise invalid()
        wanted = {dim: int(getattr(profile, f"executor_{dim}")) for dim in _DIMENSIONS}
    else:
        wanted = _request(request).model_dump()
    if wanted["ram_bytes"] < 1:
        raise _wait("размер executor не задан") if request is None else invalid()

    base = None
    if base_ref is not None:
        base = await session.get(ResourceSharedBase, base_ref)
        if base is None:
            raise SwarmError(ErrorCode.not_found)

    max_age = timedelta(milliseconds=profile.metrics_max_age_ms)
    if metrics.measured_at is None or now - metrics.measured_at > max_age or metrics.measured_at - now > _FUTURE_SKEW:
        raise _wait("метрики устарели или не получены")

    committed, live_bases = await _committed(session)
    committed_bases = await _base_amounts(session, live_bases)
    add_base = base is not None and base.shared_base_ref not in live_bases
    candidate = dict(wanted)
    if add_base and base is not None:
        candidate["ram_bytes"] += base.ram_bytes
        candidate["disk_bytes"] += base.disk_bytes
        candidate["inodes"] += base.inodes

    _require_capacity(profile, metrics, candidate, committed, committed_bases)

    row = ResourceLeaseRow(
        resource_lease_id=uuid.uuid4(),
        revision=1,
        task_id=task_uuid,
        run_id=run_uuid,
        kind=resource_kind.value,
        profile_revision=profile.revision,
        state=ResourceLeaseState.reserved.value,
        shared_base_ref=base_ref,
        physical_ref=None,
        expires_at=now + timedelta(milliseconds=profile.lease_ttl_ms),
        measured_at=None,
        **wanted,
    )
    session.add(row)
    return _dto(row)


def _require_capacity(profile, metrics, candidate, committed, committed_bases) -> None:
    """Same dimension checks for atomic admission and its read-only diagnostic snapshot."""
    caps = _caps(profile)
    for dim in _DIMENSIONS:
        if candidate[dim] <= 0:
            continue
        if committed[dim] + committed_bases[dim] + candidate[dim] > caps[dim]:
            raise _wait(f"потолок пула: {dim}")
        free = getattr(metrics, _FREE_COLUMN[dim])
        if free is None:
            raise _wait(f"неизвестная метрика: {dim}")
        if candidate[dim] > free:
            raise _wait(f"измеренный остаток: {dim}")


async def executor_fits(session: AsyncSession) -> bool:
    """SELECT-only estimate for alerts; only reserve under row locks can grant admission."""
    with session.no_autoflush:
        profile = await load_singleton(session, ResourceProfile)
        metrics = await load_singleton(session, ResourceMetrics)
        now = await db_now(session)
        wanted = {dim: int(getattr(profile, f"executor_{dim}")) for dim in _DIMENSIONS}
        if not profile.configured or wanted["ram_bytes"] < 1:
            return False
        max_age = timedelta(milliseconds=profile.metrics_max_age_ms)
        if metrics.measured_at is None or now - metrics.measured_at > max_age or metrics.measured_at - now > _FUTURE_SKEW:
            return False
        committed, bases = await _committed(session)
        committed_bases = await _base_amounts(session, bases)
        try:
            _require_capacity(profile, metrics, wanted, committed, committed_bases)
        except SwarmError as exc:
            if exc.code is ErrorCode.resource_wait:
                return False
            raise
    return True


# ---- жизненный цикл lease'а ----------------------------------------------------------------------


@database_errors
async def activate(
    session: AsyncSession,
    resource_lease_id: uuid.UUID | str,
    *,
    expected_revision: str,
    physical_ref: str,
) -> ResourceLease:
    """reserved → active: процесс реально запущен (actuator сообщает физическую ссылку, наружу она не идёт)."""
    try:
        ref = _PHYSICAL_REF.validate_python(physical_ref)
        assert_no_secrets(ref)
    except ValidationError as exc:
        raise error_from_validation(exc) from exc
    except GuardViolation as violation:
        raise error_from_guard(violation) from None
    if not ref:
        raise invalid()
    row = await _lock_lease(session, resource_lease_id)
    if row.state == ResourceLeaseState.active.value and row.physical_ref == ref:
        return _dto(row)  # повтор той же активации
    _check_revision(row, expected_revision)
    if row.state != ResourceLeaseState.reserved.value:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(row.revision))
    profile = await load_singleton(session, ResourceProfile)
    now = await db_now(session)
    if row.expires_at <= now:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(row.revision))
    row.state = ResourceLeaseState.active.value
    row.physical_ref = ref
    row.measured_at = now
    row.expires_at = now + timedelta(milliseconds=profile.lease_ttl_ms)
    row.revision += 1
    await session.flush()
    return _dto(row)


@database_errors
async def renew(
    session: AsyncSession, resource_lease_id: uuid.UUID | str, *, expected_revision: str | None = None
) -> ResourceLease:
    """Свежее измерение живого lease'а продлевает срок. Просроченный (`orphaned`) сам не оживает: нужна сверка."""
    row = await _lock_lease(session, resource_lease_id)
    _check_revision(row, expected_revision)
    now = await db_now(session)
    if row.state != ResourceLeaseState.active.value or row.expires_at <= now:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(row.revision))
    profile = await load_singleton(session, ResourceProfile)
    row.measured_at = now
    row.expires_at = now + timedelta(milliseconds=profile.lease_ttl_ms)
    row.revision += 1
    await session.flush()
    return _dto(row)


@database_errors
async def sweep_expired(session: AsyncSession) -> int:
    """Просроченные `reserved`/`active` → `orphaned`. Ресурс остаётся занятым: срок не доказывает, что процесса нет."""
    now = await db_now(session)
    result = await session.execute(
        update(ResourceLeaseRow)
        .where(
            ResourceLeaseRow.state.in_((ResourceLeaseState.reserved.value, ResourceLeaseState.active.value)),
            ResourceLeaseRow.expires_at <= now,
        )
        .values(state=ResourceLeaseState.orphaned.value, revision=ResourceLeaseRow.revision + 1)
    )
    return int(result.rowcount or 0)


@database_errors
async def begin_release(
    session: AsyncSession, resource_lease_id: uuid.UUID | str, *, expected_revision: str | None = None
) -> ResourceLease:
    """Освобождение начато (`releasing`), но ресурс по-прежнему занят до подтверждения отсутствия процесса."""
    row = await _lock_lease(session, resource_lease_id)
    if row.state in (ResourceLeaseState.releasing.value, ResourceLeaseState.released.value):
        return _dto(row)
    _check_revision(row, expected_revision)
    row.state = ResourceLeaseState.releasing.value
    row.revision += 1
    await session.flush()
    return _dto(row)


@database_errors
async def begin_release_for_run(session: AsyncSession, run_id: uuid.UUID | str) -> int:
    """Запуск закончился или отозван: его lease'ы переходят в `releasing` (но не в `released`)."""
    result = await session.execute(
        update(ResourceLeaseRow)
        .where(
            ResourceLeaseRow.run_id == uuid_of(run_id),
            ResourceLeaseRow.state.in_(
                (
                    ResourceLeaseState.reserved.value,
                    ResourceLeaseState.active.value,
                    ResourceLeaseState.orphaned.value,
                )
            ),
        )
        .values(state=ResourceLeaseState.releasing.value, revision=ResourceLeaseRow.revision + 1)
    )
    return int(result.rowcount or 0)


@database_errors
async def confirm_released(
    session: AsyncSession,
    resource_lease_id: uuid.UUID | str,
    *,
    ack_id: uuid.UUID | str,
    absence_confirmed: bool,
) -> ResourceLease:
    """releasing → released — только с подтверждением отсутствия процесса/контекста/выделений и durable ack."""
    if absence_confirmed is not True:
        raise invalid()
    ack = uuid_of(ack_id)
    row = await _lock_lease(session, resource_lease_id)
    if row.state == ResourceLeaseState.released.value:
        if row.release_ack_id == ack:
            return _dto(row)  # повтор того же подтверждения
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(row.revision))
    if row.state != ResourceLeaseState.releasing.value:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(row.revision))
    released_at = await db_now(session)  # запрос — до правки строки: автоflush не должен записать полусостояние
    row.state = ResourceLeaseState.released.value
    row.released_at = released_at
    row.release_ack_id = ack
    row.revision += 1
    await session.flush()
    return _dto(row)


# ---- чтение ----------------------------------------------------------------------------------------


@database_errors
async def get_lease(session: AsyncSession, resource_lease_id: uuid.UUID | str) -> ResourceLease:
    row = await session.get(ResourceLeaseRow, uuid_of(resource_lease_id), populate_existing=True)
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return _dto(row)


@database_errors
async def list_leases(
    session: AsyncSession,
    *,
    task_id: uuid.UUID | str | None = None,
    run_id: uuid.UUID | str | None = None,
    include_released: bool = False,
) -> list[ResourceLease]:
    stmt = select(ResourceLeaseRow).order_by(ResourceLeaseRow.created_at, ResourceLeaseRow.resource_lease_id)
    if task_id is not None:
        stmt = stmt.where(ResourceLeaseRow.task_id == uuid_of(task_id))
    if run_id is not None:
        stmt = stmt.where(ResourceLeaseRow.run_id == uuid_of(run_id))
    if not include_released:
        stmt = stmt.where(ResourceLeaseRow.state.in_(_OCCUPYING))
    return [_dto(row) for row in await session.scalars(stmt.execution_options(populate_existing=True))]


@database_errors
async def get_usage(session: AsyncSession) -> ResourceUsage:
    """Потолки, занятое и остаток по плану (без измеренных метрик): то, что показывается владельцу."""
    profile = await load_singleton(session, ResourceProfile)
    committed, live_bases = await _committed(session)
    bases = await _base_amounts(session, live_bases)
    used = {dim: committed[dim] + bases[dim] for dim in _DIMENSIONS}
    caps = _caps(profile)
    return ResourceUsage(
        profile_revision=int_to_rev(profile.revision),
        configured=profile.configured,
        caps=_totals(caps),
        committed=_totals(used),
        available=_totals({dim: max(caps[dim] - used[dim], 0) for dim in _DIMENSIONS}),
    )

