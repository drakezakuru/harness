"""Оркестратор (ORCH-02…04): лидерство с `leader_epoch`, очередь с приоритетами и старением, диспетчер.

Лидерство — fencing, а не «замок»: новый лидер берёт lease только после явной смены эпохи, а старый, потеряв срок,
больше ничего не запускает (`start_task` и авторизация run проверяют holder и epoch). Диспетчер каждый кандидат
запускает в ОТДЕЛЬНОЙ транзакции: отказ одного (нет ресурса, чужая правка) не откатывает остальных. Приоритет задаёт
только порядок — полномочий, бюджета и лимитов памяти он не расширяет (→ п. B31).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal, Protocol

from sqlalchemy import Integer, exists, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import LeaderLease, SystemControl, Task, TaskHold
from swarmdeck.core.models.roy_control import RoyJobSpec
from swarmdeck.services import leases, preemption, readiness
from swarmdeck.services.common import database_errors, db_now, load_singleton, uuid_of
from swarmdeck.services.harness_context import is_harness
from swarmdeck.wire.c01_lease import StartedTaskRun
from swarmdeck.wire.enums import TaskState
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import int_to_rev

log = logging.getLogger("swarmdeck.orchestrator")

LEADER_NAME = "orchestrator"
LEADER_TTL = timedelta(seconds=60)
MAX_PRIORITY = 5
AGING_STEP = timedelta(minutes=15)
CANDIDATE_LIMIT = 16  # backpressure: длинный dispatch не удерживает leader/resource keeper


# ---- лидерство --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Leadership:
    holder_id: uuid.UUID
    leader_epoch: int
    expires_at: datetime


def _lost() -> SwarmError:
    return SwarmError(ErrorCode.authority_unavailable)


async def _lock_leader(session: AsyncSession) -> LeaderLease | None:
    await session.execute(
        pg_insert(LeaderLease)
        .values(name=LEADER_NAME, holder_id=uuid.UUID(int=0), leader_epoch=0, expires_at=func.now() - timedelta(seconds=1))
        .on_conflict_do_nothing(index_elements=[LeaderLease.name])
    )
    return await session.scalar(
        select(LeaderLease).where(LeaderLease.name == LEADER_NAME).execution_options(populate_existing=True).with_for_update()
    )


@database_errors
async def acquire_leadership(
    session: AsyncSession, holder_id: uuid.UUID | str, *, ttl: timedelta = LEADER_TTL
) -> Leadership:
    """Стать лидером. Живого чужого лидера не вытесняем; просроченного заменяем с НОВОЙ эпохой.

    Повторный вызов действующего лидера срок не продлевает и эпоху не меняет (продление — `renew_leadership`).
    """
    holder = uuid_of(holder_id)
    row = await _lock_leader(session)
    if row is None:
        raise _lost()
    now = await db_now(session)
    if row.expires_at > now:
        if row.holder_id != holder:
            raise _lost()
        return Leadership(row.holder_id, row.leader_epoch, row.expires_at)
    row.holder_id = holder
    row.leader_epoch += 1
    row.expires_at = now + ttl
    row.revision += 1
    await session.flush()
    return Leadership(holder, row.leader_epoch, row.expires_at)


@database_errors
async def renew_leadership(
    session: AsyncSession, holder_id: uuid.UUID | str, leader_epoch: int, *, ttl: timedelta = LEADER_TTL
) -> Leadership:
    """Продлить lease. Потерявший срок лидер молча не возвращается: нужна новая эпоха через `acquire_leadership`."""
    holder = uuid_of(holder_id)
    row = await _lock_leader(session)
    if row is None:
        raise _lost()
    now = await db_now(session)
    if row.holder_id != holder or row.leader_epoch != leader_epoch or row.expires_at <= now:
        raise _lost()
    row.expires_at = now + ttl
    row.revision += 1
    await session.flush()
    return Leadership(holder, row.leader_epoch, row.expires_at)


@database_errors
async def release_leadership(session: AsyncSession, holder_id: uuid.UUID | str, leader_epoch: int) -> bool:
    """Добровольно отдать lease (срок = сейчас); эпоха не откатывается, следующий лидер получит большую."""
    holder = uuid_of(holder_id)
    row = await _lock_leader(session)
    if row is None or row.holder_id != holder or row.leader_epoch != leader_epoch:
        return False
    row.expires_at = await db_now(session)
    row.revision += 1
    await session.flush()
    return True


# ---- очередь ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Candidate:
    task_id: str
    revision: str
    role: str
    priority: int
    effective_priority: int
    queued_at: datetime
    execution: Literal["default", "harness"] = "default"


def _effective_priority(step: timedelta):
    """База + число полных шагов ожидания, не больше MAX_PRIORITY; возраст — от `queued_at` (очередь на ресурс не сбрасывает его)."""
    age = func.greatest(func.extract("epoch", func.clock_timestamp() - Task.queued_at), 0)
    steps = func.floor(age / step.total_seconds()).cast(Integer)
    return func.least(MAX_PRIORITY, Task.priority + steps)


@database_errors
async def list_candidates(
    session: AsyncSession, *, limit: int = CANDIDATE_LIMIT, aging_step: timedelta = AGING_STEP,
    include_harness: bool = False,
) -> list[Candidate]:
    """Задачи `queued` без holds: сначала с меткой «запустить сейчас», затем эффективный приоритет ↓, FIFO по `queued_at`, id.

    `include_harness` — только когда подключённый launcher умеет исполнять harness (`supports_harness`); иначе такие
    задачи отфильтрованы ДО LIMIT и не вытесняют обычные."""
    effective = _effective_priority(aging_step).label("effective")
    conditions = [
        Task.state == TaskState.queued.value,
        Task.active_run_id.is_(None),
        ~exists().where(TaskHold.task_id == Task.id),
        # Задача, потерявшая аренду, ждёт паузу backoff: иначе она выдаётся снова мгновенно.
        (Task.retry_after.is_(None)) | (Task.retry_after <= func.now()),
        # Задачи роя исполняет roy-worker узла, а не диспетчер: иначе он забирает их первым.
        ~exists().where(RoyJobSpec.task_id == Task.id),
    ]
    if not include_harness:
        # Match is_harness: any reserved key on an object, regardless of value.
        # Filter unavailable execution before LIMIT so it cannot starve default work.
        conditions.append(((func.jsonb_typeof(Task.params) == "object") & Task.params.has_key("harness_v1")).is_not(True))
    stmt = (
        select(Task.id, Task.revision, Task.role, Task.priority, effective, Task.queued_at, Task.params)
        .where(*conditions)
        .order_by(Task.run_now_at.is_not(None).desc(), effective.desc(), Task.queued_at, Task.id)
        .limit(limit)
    )
    return [
        Candidate(str(row.id), int_to_rev(row.revision), row.role, row.priority, int(row.effective), row.queued_at,
                  "harness" if is_harness(row.params) else "default")
        for row in (await session.execute(stmt)).all()
    ]


# ---- диспетчер --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class LaunchSpec:
    """Что нужно для запуска: пакет промптов, адаптер и права (их определяет часть 05; диспетчер их не придумывает)."""

    prompt_bundle_id: uuid.UUID
    adapter_digest: str
    capabilities: tuple[str, ...] = ()
    policy_revision: int = 1
    execution: Literal["default", "harness"] = "default"


class LaunchPlanner(Protocol):
    async def plan(self, candidate: Candidate) -> LaunchSpec | None:
        """`None` — запускать нечем (нет роли/адаптера): задача остаётся в очереди."""


@dataclass(frozen=True)
class LaunchOutcome:
    """Итог попытки actuator'а: `started` — процесс пошёл (дальше первый heartbeat); `not_started`/`failed` — доказано."""

    kind: Literal["started", "not_started", "failed", "unknown"]
    reason: str | None = None
    operation_id: uuid.UUID | None = None  # для `unknown`: внешняя операция, итог которой неизвестен (ждёт сверки)


class LaunchNotStarted(Exception):
    """Исключение launcher'а с доказательством: до точки входа в исполнение ничего не произошло (отказ проверки)."""


class Launcher(Protocol):
    async def launch(self, started: StartedTaskRun, candidate: Candidate) -> LaunchOutcome: ...


@dataclass
class DispatchReport:
    started: list[StartedTaskRun] = field(default_factory=list)
    waiting_resource: int = 0
    skipped: int = 0
    stopped: str | None = None  # paused | network_not_ready | no_authority | None
    outcomes: dict[str, LaunchOutcome] = field(default_factory=dict)
    preempted: list[tuple[str, str]] = field(default_factory=list)  # (жертва, ради кого): «запустить сейчас»


_GLOBAL_STOPS = {
    ErrorCode.system_paused: "paused",
    ErrorCode.network_not_ready: "network_not_ready",
    ErrorCode.authority_unavailable: "no_authority",
}


async def holds_leadership(session: AsyncSession, leadership: Leadership, *, lock: bool = False) -> bool:
    """Lease всё ещё у этого holder'а той же эпохи и не истёк по часам БД. `lock` — блокировка на чтение: пока транзакция
    не закончилась, другой процесс не сможет перехватить лидерство (нужно тем, кто подтверждает что-то от имени лидера)."""
    now = await db_now(session)
    stmt = select(LeaderLease).where(LeaderLease.name == LEADER_NAME).execution_options(populate_existing=True)
    row = await session.scalar(stmt.with_for_update(read=True) if lock else stmt)
    return (
        row is not None
        and row.holder_id == leadership.holder_id
        and row.leader_epoch == leadership.leader_epoch
        and row.expires_at > now
    )


async def _closed_gate(session: AsyncSession, leadership: Leadership) -> str | None:
    """Глобальное условие, при котором запускать нечего: потеря лидерства, пауза, нет `dispatch_ready` или готовности сети."""
    if not await holds_leadership(session, leadership):
        return "no_authority"
    control = await load_singleton(session, SystemControl)
    if control.paused:
        return "paused"
    if not control.dispatch_ready:
        return "no_authority"
    if not (await readiness.evaluate(session)).valid:
        return "network_not_ready"
    return None


async def dispatch_cycle(
    sessionmaker: async_sessionmaker[AsyncSession],
    leadership: Leadership,
    planner: LaunchPlanner,
    launcher: Launcher,
    *,
    limit: int = CANDIDATE_LIMIT,
    aging_step: timedelta = AGING_STEP,
) -> DispatchReport:
    """Один проход: кандидаты по порядку очереди; каждый — отдельная транзакция допуска; нехватка ресурса не блокирует
    следующих; глобальные условия (пауза, готовность сети, потеря лидерства) останавливают проход целиком."""
    report = DispatchReport()
    harness_ready = getattr(launcher, "supports_harness", False) is True  # реальный harness adapter подключён только явно
    async with transaction(sessionmaker) as session:
        report.stopped = await _closed_gate(session, leadership)  # подсказка и экономия: сами запуски проверяют то же в транзакции
        if report.stopped is not None:
            return report
        if harness_ready:
            candidates = await list_candidates(session, limit=limit, aging_step=aging_step, include_harness=True)
        else:
            candidates = await list_candidates(session, limit=limit, aging_step=aging_step)

    report.preempted = (await preemption.preempt_cycle(sessionmaker)).preempted  # освобождение ждёт ack: запуск — в следующем проходе

    for candidate in candidates:
        if candidate.execution == "harness" and not harness_ready:
            report.skipped += 1
            report.outcomes[candidate.task_id] = LaunchOutcome("not_started", "harness adapter unavailable")
            continue
        spec = await planner.plan(candidate)
        if spec is None:
            report.skipped += 1
            continue
        try:
            async with transaction(sessionmaker) as session:
                from swarmdeck.services.tasks import _lock_control, _lock_task_tree
                await _lock_control(session)
                _, rows = await _lock_task_tree(session, uuid.UUID(candidate.task_id))
                task = rows[uuid.UUID(candidate.task_id)]
                # Сохранённый дискриминатор, кандидат и план должны совпасть; harness — только при подключённом адаптере.
                persisted = "harness" if is_harness(task.params) else "default"
                if persisted != spec.execution or persisted != candidate.execution or (persisted == "harness" and not harness_ready):
                    report.skipped += 1
                    continue
                started = await leases.start_task(
                    session,
                    candidate.task_id,
                    expected_revision=candidate.revision,
                    holder_id=leadership.holder_id,
                    leader_epoch=leadership.leader_epoch,  # эпоха проверяется под блокировкой: прежняя эпоха того же holder'а не лидер
                    prompt_bundle_id=spec.prompt_bundle_id,
                    adapter_digest=spec.adapter_digest,
                    capabilities=spec.capabilities,
                    policy_revision=spec.policy_revision,
                )
        except SwarmError as exc:
            if exc.code in _GLOBAL_STOPS:
                report.stopped = _GLOBAL_STOPS[exc.code]
                break
            if exc.code is ErrorCode.resource_wait:
                report.waiting_resource += 1  # задача остаётся queued; ниже по очереди может влезть другая
            else:
                report.skipped += 1  # кандидата успели изменить (revision/состояние) — в следующем проходе
            continue
        report.started.append(started)
        try:
            outcome = await launcher.launch(started, candidate)
        except Exception as exc:  # noqa: BLE001 — исполнитель упал: запуск не должен остаться в `starting` до таймаута watchdog
            log.exception("запуск %s: исполнитель упал: %s", started.run_id, type(exc).__name__)
            if candidate.execution == "harness" and not isinstance(exc, LaunchNotStarted):
                # Серверный runtime мог пройти точку входа до исключения: «не запущен» не доказан. Исход неизвестен и ждёт
                # сверки (receipt + проверка живости runtime), а не слепого повтора (→ B30).
                outcome = LaunchOutcome("unknown", "исход запуска harness неизвестен", operation_id=uuid.uuid4())
            else:
                # run отзывается в `record_start_outcome(not_started)`: если процесс всё же успел пойти, его heartbeat не пройдёт,
                # а сверка после перезапуска остановит сироту
                outcome = LaunchOutcome("not_started", "исполнитель завершился ошибкой при запуске")
        report.outcomes[started.run_id] = outcome
        if outcome.kind != "started":
            await _record_failed_launch(sessionmaker, started, candidate, outcome)
        # Дать leader-keeper и heartbeat'ам выполниться между запусками.
        await asyncio.sleep(0)
    return report


async def _record_failed_launch(
    sessionmaker: async_sessionmaker[AsyncSession], started: StartedTaskRun, candidate: Candidate, outcome: LaunchOutcome
) -> None:
    """Доказанный неуспех запуска фиксирует лидер: `not_started` возвращает задачу в очередь, `failed` — в failed."""
    try:
        async with transaction(sessionmaker) as session:
            snapshot = await session.get(Task, uuid.UUID(candidate.task_id), populate_existing=True)
            assert snapshot is not None
            await leases.record_start_outcome(
                session,
                candidate.task_id,
                run_id=started.run_id,
                expected_revision=int_to_rev(snapshot.revision),
                outcome=outcome.kind,
                reason=outcome.reason or "запуск не удался",
                operation_id=outcome.operation_id,
            )
    except SwarmError as exc:
        if exc.code not in (ErrorCode.stale_run, ErrorCode.state_conflict, ErrorCode.stale_revision):
            raise
        # запуск уже отозван (СТОП, watchdog): задачей и ресурсом занимается штатный путь отзыва, а не этот
        log.info("запуск %s: итог неуспеха не записан, запуск уже отозван (%s)", started.run_id, exc.code.value)

