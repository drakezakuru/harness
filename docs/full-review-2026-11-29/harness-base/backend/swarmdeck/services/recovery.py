"""ORCH-08: сверка после перезапуска. БД — источник истины, контейнеры сверяются с ней по меткам `run_id`.

Лидер получает от actuator'а список контейнеров (подставной интерфейс; реальный — часть 07/12) и:
* контейнер без активного запуска (сирота, запуск уже отозван) — останавливает;
* активный запуск без контейнера — закрывает как `lost`: задача возвращается в очередь и продолжит с чекпоинта, а если у неё
  есть неоднозначное внешнее действие (`dispatched`/`unknown`) — ждёт сверки, и повтора вслепую нет (→ п. B30, B29);
* активный запуск с контейнером — не трогает.
Список не получен (ошибка actuator'а) — ничего не меняем: отсутствие нельзя доказать. Пауза системы восстановлению не мешает:
оно только убирает мусор и не запускает ничего нового.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Protocol

from sqlalchemy import and_, exists, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.core.models.budget import BudgetReservation
from swarmdeck.core.models.core import (
    AgentRun,
    ExternalOperation,
    LeaderLease,
    OperationAttempt,
    Task,
    TaskWait,
)
from swarmdeck.services import leases, resources, tasks
from swarmdeck.services.common import db_now
from swarmdeck.services.orchestrator import LEADER_NAME, Leadership, holds_leadership
from swarmdeck.wire.enums import (
    OperationKind,
    OperationSafety,
    OperationState,
    RunStatus,
    TaskState,
    WaitReason,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import int_to_rev

log = logging.getLogger("swarmdeck.recovery")
_RACE_CODES = (ErrorCode.stale_revision, ErrorCode.stale_run, ErrorCode.state_conflict, ErrorCode.not_found)
_LIVE = (RunStatus.starting.value, RunStatus.running.value, RunStatus.stopping.value)
_FREE_RETRY_KINDS = (OperationKind.llm.value, OperationKind.search.value, OperationKind.fetch.value)  # вызов модели и чтение; запуск/управление хостом — нет


def _has_reservation():
    """Платный вызов: у его попытки есть резерв бюджета. Такой вызов повтор вслепую не получает — он ждёт сверки владельцем (→ п. B30)."""
    return exists().where(
        OperationAttempt.operation_id == ExternalOperation.operation_id, BudgetReservation.attempt_id == OperationAttempt.attempt_id
    )


def _free_retry():
    return and_(
        ExternalOperation.safety == OperationSafety.read_only.value, ExternalOperation.kind.in_(_FREE_RETRY_KINDS), ~_has_reservation()
    )


_AMBIGUOUS = (OperationState.dispatched.value, OperationState.unknown.value)


@dataclass(frozen=True)
class ContainerInfo:
    physical_ref: str
    run_id: str | None  # метка контейнера; None — метки нет (чужой или битый)


class ContainerInventory(Protocol):
    async def list_containers(self) -> list[ContainerInfo]: ...

    async def kill(self, physical_ref: str) -> bool:
        """`True` — контейнер остановлен и отсутствие подтверждено."""


@dataclass
class RecoveryReport:
    skipped_reason: str | None = None
    kept: list[str] = field(default_factory=list)
    requeued: list[str] = field(default_factory=list)
    waiting_reconcile: list[str] = field(default_factory=list)
    orphans_killed: list[str] = field(default_factory=list)
    orphans_failed: list[str] = field(default_factory=list)
    stopped: list[str] = field(default_factory=list)  # отозванные запуски, чья остановка теперь подтверждена
    skipped: int = 0


async def _is_leader(session: AsyncSession, leadership: Leadership) -> bool:
    row = await session.scalar(select(LeaderLease).where(LeaderLease.name == LEADER_NAME))
    now = await db_now(session)
    return (
        row is not None
        and row.holder_id == leadership.holder_id
        and row.leader_epoch == leadership.leader_epoch
        and row.expires_at > now
    )


async def _active_runs(session: AsyncSession) -> list[AgentRun]:
    stmt = select(AgentRun).where(AgentRun.finished_at.is_(None), AgentRun.status.in_(_LIVE)).order_by(AgentRun.issued_at)
    return list((await session.scalars(stmt.execution_options(populate_existing=True))).all())


async def _ambiguous_operation(session: AsyncSession, task_id: uuid.UUID) -> uuid.UUID | None:
    return await session.scalar(
        select(ExternalOperation.operation_id)
        .where(
            ExternalOperation.task_id == task_id, ExternalOperation.state.in_(_AMBIGUOUS),
            ~_free_retry(),  # чтение повторяется свободно (→ п. B30), сверка не нужна
        )
        .order_by(ExternalOperation.operation_id)
        .limit(1)
    )


async def _confirm_absent(sessionmaker: async_sessionmaker[AsyncSession], run_id: uuid.UUID) -> None:
    """Контейнера нет (доказано списком) — освобождение ресурса подтверждается."""
    async with transaction(sessionmaker) as session:
        for lease in await resources.list_leases(session, run_id=str(run_id)):
            if lease.state.value == "releasing":
                await resources.confirm_released(
                    session, lease.resource_lease_id, ack_id=uuid.uuid4(), absence_confirmed=True
                )


async def release_finished_leases(
    sessionmaker: async_sessionmaker[AsyncSession],
    leadership: Leadership,
    inventory: ContainerInventory,
) -> list[str]:
    """Освободить `releasing` lease'ы завершённых запусков, если физического контейнера уже нет.

    После падения процесса между завершением run и подтверждением release эти
    строки иначе остаются `releasing` навсегда и держат ёмкость. Подтверждение
    только для run с `finished_at`, поэтому живая работа другого процесса не
    затрагивается.
    """
    try:
        containers = await inventory.list_containers()
    except Exception as exc:  # noqa: BLE001 — отсутствие доказано только успешным списком
        log.warning("releasing leases: инвентарь контейнеров недоступен (%s)", type(exc).__name__)
        return []
    live = {item.run_id for item in containers if item.run_id}
    async with transaction(sessionmaker) as session:
        if not await _is_leader(session, leadership):
            return []
        releasing = [
            (lease.resource_lease_id, lease.run_id)
            for lease in await resources.list_leases(session)
            if lease.state.value == "releasing" and lease.run_id is not None
        ]
    released: list[str] = []
    for lease_id, run_id in releasing:
        if run_id in live:
            continue
        try:
            async with transaction(sessionmaker) as session:
                if not await _is_leader(session, leadership):
                    break
                run = await session.get(AgentRun, uuid.UUID(run_id), populate_existing=True)
                if run is None or run.finished_at is None:
                    continue
                await resources.confirm_released(
                    session, lease_id, ack_id=uuid.uuid4(), absence_confirmed=True
                )
            released.append(str(lease_id))
        except (SwarmError, ValueError):
            continue
    return released


EXPIRED_GRACE = timedelta(seconds=30)


async def recover_expired(
    sessionmaker: async_sessionmaker[AsyncSession], leadership: Leadership, inventory: ContainerInventory
) -> RecoveryReport:
    """В работе процесса: запуск, чей lease истёк, а исполнителя нет (цикл остановился, не завершив задачу), закрывается как `lost`
    и возвращается в очередь по тем же правилам, что после перезапуска. Живые контейнеры и свежие запуски не трогаются, сирот никто не убивает."""
    return await recover_after_boot(sessionmaker, leadership, inventory, expired_only=True)


async def recover_after_boot(
    sessionmaker: async_sessionmaker[AsyncSession], leadership: Leadership, inventory: ContainerInventory, *, expired_only: bool = False
) -> RecoveryReport:
    report = RecoveryReport()
    async with transaction(sessionmaker) as session:
        if not await _is_leader(session, leadership):
            report.skipped_reason = "no_authority"
            return report
    try:
        containers = await inventory.list_containers()
    except Exception:  # noqa: BLE001 — любой отказ actuator'а: отсутствие не доказано, ничего не трогаем
        log.warning("список контейнеров не получен: восстановление пропущено")
        report.skipped_reason = "inventory_unavailable"
        return report

    async with transaction(sessionmaker) as session:
        now = await db_now(session)
        active = {
            str(run.run_id): (run.run_id, str(run.task_id), run.status, run.leader_epoch)
            for run in await _active_runs(session)
            if not expired_only or (run.status != RunStatus.stopping.value and run.expires_at < now - EXPIRED_GRACE)
        }
        if expired_only and not active:
            return report

    present: set[str] = set()  # запуски, чей контейнер жив и нужен
    killed: set[str] = set()  # запуски, чей контейнер мы остановили (отсутствие доказано)
    stuck: set[str] = set()  # контейнер остановить не удалось
    for container in containers:
        known = active.get(container.run_id) if container.run_id is not None else None
        if expired_only:
            if known is None:
                continue  # сирот в рабочем режиме не трогаем
            if known[3] == leadership.leader_epoch:
                present.add(container.run_id)  # исполнитель жив: lease продлит он сам
                continue
            # запуск прежней эпохи лидера: его токен уже не годен — контейнер останавливается, как при старте
        if known is not None and known[2] != RunStatus.stopping.value and known[3] == leadership.leader_epoch:
            present.add(container.run_id)
            continue
        # запуск прежней эпохи лидера: его токен уже не проходит проверку (fencing), продолжить его нельзя — контейнер останавливается
        # сирота: метки нет, запуск неизвестен/закрыт или уже отозван и ждёт остановки
        if await inventory.kill(container.physical_ref):
            report.orphans_killed.append(container.physical_ref)
            if container.run_id in active:
                killed.add(container.run_id)
        else:
            report.orphans_failed.append(container.physical_ref)
            if container.run_id in active:
                stuck.add(container.run_id)

    for run_key, (run_id, task_id, status, _epoch) in active.items():
        if run_key in present:
            report.kept.append(run_key)
        elif run_key in stuck:
            report.skipped += 1  # контейнер остановить не удалось — отсутствие не доказано
        elif status == RunStatus.stopping.value:
            await _finish_stopping(sessionmaker, run_id, report, leadership)
        else:
            await _recover_run(sessionmaker, run_id, task_id, status, report, leadership)
    return report


async def _finish_stopping(
    sessionmaker: async_sessionmaker[AsyncSession], run_id: uuid.UUID, report: RecoveryReport, leadership: Leadership
) -> None:
    """Запуск уже отозван и ждал остановки; контейнера нет (или убит) — штатное завершение и подтверждение освобождения."""
    try:
        async with transaction(sessionmaker) as session:
            if not await holds_leadership(session, leadership, lock=True):  # список контейнеров мог устареть: лидерство — прямо сейчас
                report.skipped += 1
                return
            task = await session.get(Task, (await session.get(AgentRun, run_id)).task_id, populate_existing=True)  # type: ignore[union-attr]
            assert task is not None
            await leases.confirm_run_stopped(
                session, run_id, expected_revision=int_to_rev(task.revision) if task.active_run_id == run_id else None
            )
    except SwarmError as exc:
        if exc.code not in _RACE_CODES:
            raise
        report.skipped += 1
        return
    await _confirm_absent(sessionmaker, run_id)
    report.stopped.append(str(run_id))


async def _recover_run(
    sessionmaker: async_sessionmaker[AsyncSession], run_id: uuid.UUID, task_id: str, status: str, report: RecoveryReport,
    leadership: Leadership,
) -> None:
    try:
        async with transaction(sessionmaker) as session:
            if not await holds_leadership(session, leadership, lock=True):
                report.skipped += 1
                return
            task = await session.get(Task, uuid.UUID(task_id), populate_existing=True)
            assert task is not None
            if task.active_run_id != run_id:
                report.skipped += 1  # запуск уже не активный у задачи (отозван/перезапущен) — оставляем штатному пути
                return
            operation_id = await _ambiguous_operation(session, task.id)
            await leases.recover_lost_run(
                session, run_id, expected_revision=int_to_rev(task.revision), operation_id=operation_id
            )
        (report.waiting_reconcile if operation_id is not None else report.requeued).append(str(task_id))
    except SwarmError as exc:
        if exc.code not in _RACE_CODES:
            raise
        report.skipped += 1
        return
    await _confirm_absent(sessionmaker, run_id)
    log.info("запуск %s закрыт как потерянный (%s)", run_id, status)


_LIVE_RUN = (RunStatus.starting.value, RunStatus.running.value, RunStatus.stopping.value)


async def release_reconciled(sessionmaker: async_sessionmaker[AsyncSession], leadership: Leadership) -> list[str]:
    """Ожидания `reconciliation`, которые больше нечем держать: настоящая операция сверена (`succeeded`/`failed`), либо операции нет
    (неизвестный исход запуска без записи сверки) и у задачи не осталось живых запусков. Без этого прохода такая задача ждала бы вечно:
    сверка операции задачу не будит. Только лидер; каждое ожидание — своя транзакция."""
    async with transaction(sessionmaker) as session:
        rows = (
            await session.execute(
                select(TaskWait.wait_id, TaskWait.task_id, TaskWait.operation_id)
                .join(Task, Task.wait_id == TaskWait.wait_id)
                .where(TaskWait.reason == WaitReason.reconciliation.value, TaskWait.satisfied.is_(False), Task.state == TaskState.waiting.value)
                .limit(100)
            )
        ).all()
        ready: list[tuple[uuid.UUID, uuid.UUID]] = []
        for wait_id, task_id, operation_id in rows:
            operation = None if operation_id is None else await session.get(ExternalOperation, operation_id)
            if operation is not None:
                free_retry = bool(await session.scalar(select(ExternalOperation.operation_id).where(
                    ExternalOperation.operation_id == operation.operation_id, _free_retry()
                )))
                done = operation.state in (OperationState.succeeded.value, OperationState.failed.value) or free_retry
            else:
                live = await session.scalar(select(AgentRun.run_id).where(AgentRun.task_id == task_id, AgentRun.status.in_(_LIVE_RUN)).limit(1))
                done = live is None
            if done:
                ready.append((wait_id, task_id))
    released: list[str] = []
    for wait_id, task_id in ready:
        try:
            async with transaction(sessionmaker) as session:
                if not await holds_leadership(session, leadership, lock=True):
                    break
                if await tasks.release_reconciled_wait(session, task_id, wait_id=wait_id):
                    released.append(str(task_id))
        except SwarmError as exc:
            if exc.code not in _RACE_CODES:
                raise
    return released
