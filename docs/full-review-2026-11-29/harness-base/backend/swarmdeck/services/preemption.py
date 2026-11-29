"""ORCH-04: «Запустить сейчас» (вытеснение) и алерт о голодании очереди.

Команда владельца только ставит метку `run_now_at` (порядок очереди: такие задачи идут первыми). Вытесняет лидер в своём
проходе: одна жертва на задачу — самая низкоприоритетная `running` с чекпоинтом (при равенстве — не «важная», затем та, что
стартовала позже: меньше потеряет). Освобождение ресурса идёт обычным путём (ack actuator'а), поэтому запуск ждёт его.
Вытеснение не обходит паузу, готовность сети, СТОП и допуск ресурсов: всё это проверяет сам запуск. Когда задача получила
место (или стала терминальной/отменена), жертва автоматически возвращается в очередь — на «проседание» приоритета это не влияет.
Алерт о голодании — однократный на эпизод ожидания; причина грубая, без чисел пула.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import AgentCheckpoint, AgentRun, SystemControl, Task, TaskHold
from swarmdeck.services import readiness, resources, tasks
from swarmdeck.services.common import database_errors, db_now, load_singleton
from swarmdeck.services.runtime_roles import RUNTIME_ROLES_INFO, role_supported
from swarmdeck.services.tasks import PREEMPT_REASON_PREFIX
from swarmdeck.wire.c02_task import TaskSnapshot
from swarmdeck.wire.c12_resource import ResourceKind
from swarmdeck.wire.enums import HoldKind, TaskState
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import int_to_rev

log = logging.getLogger("swarmdeck.preemption")

QUEUE_ALERT_AFTER = timedelta(hours=2)
_RACE_CODES = (ErrorCode.stale_revision, ErrorCode.state_conflict, ErrorCode.not_found)


@dataclass
class PreemptReport:
    preempted: list[tuple[str, str]] = field(default_factory=list)  # (жертва, ради кого)
    released: list[str] = field(default_factory=list)  # возвращённые в очередь жертвы
    waiting: int = 0  # ждёт освобождения ресурса или нет подходящей жертвы


@dataclass(frozen=True)
class StarvationAlert:
    task_id: str
    reason: str


async def _fits(session: AsyncSession) -> bool:
    """Влез бы executor сейчас: тот же допуск, что у запуска, в откатываемой точке (ничего не остаётся)."""
    nested = await session.begin_nested()
    try:
        await resources.reserve(session, kind=ResourceKind.executor)
    except SwarmError as exc:
        if exc.code is ErrorCode.resource_wait:
            return False
        raise
    finally:
        await nested.rollback()
    return True


async def _gate_reason(session: AsyncSession) -> str | None:
    control = await load_singleton(session, SystemControl)
    if control.paused:
        return "paused"
    if not control.dispatch_ready:
        return "not_ready"
    if not (await readiness.evaluate(session)).valid:
        return "network_not_ready"
    return None


@database_errors
async def request_run_now(
    session: AsyncSession,
    task_id: uuid.UUID | str,
    *,
    expected_revision: str,
    correlation_id: uuid.UUID | str | None = None,
) -> TaskSnapshot:
    """Метка «запустить сейчас». Пауза, `dispatch_ready` и готовность сети проверяются сразу: вытеснять впустую не будем."""
    control = await tasks._lock_control(session)
    if control.paused:
        raise SwarmError(ErrorCode.system_paused)
    if not control.dispatch_ready:
        raise SwarmError(ErrorCode.authority_unavailable)
    await readiness.require_ready(session)
    task_uuid = tasks._uuid(task_id)
    _, rows = await tasks._lock_task_tree(session, task_uuid)
    task = rows[task_uuid]
    tasks._check_revision(task, expected_revision)
    has_holds = await session.scalar(select(func.count()).select_from(TaskHold).where(TaskHold.task_id == task.id))
    if task.state != TaskState.queued.value or task.active_run_id is not None or has_holds:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(task.revision))
    if task.run_now_at is None:
        now = await tasks._db_now(session)
        task.run_now_at = now
        task.revision += 1
        task.updated_at = now
        await tasks._emit_task(
            session, "task.run_now_requested", task,
            correlation_id=None if correlation_id is None else tasks._uuid(correlation_id),
        )
    await session.flush()
    return await tasks._snapshot(session, task)


async def _pick_victim(session: AsyncSession, target_id: uuid.UUID) -> Task | None:
    stmt = (
        select(Task)
        .join(AgentRun, AgentRun.run_id == Task.active_run_id)
        .where(
            Task.state == TaskState.running.value,
            Task.id != target_id,
            exists().where(AgentCheckpoint.task_id == Task.id),  # без чекпоинта вытеснение потеряло бы работу
        )
        .order_by(Task.priority, Task.important, AgentRun.issued_at.desc(), Task.id)
        .limit(1)
    )
    return await session.scalar(stmt.execution_options(populate_existing=True))


async def _targets(session: AsyncSession, limit: int) -> list[uuid.UUID]:
    stmt = (
        select(Task.id)
        .where(
            Task.state == TaskState.queued.value,
            Task.run_now_at.is_not(None),
            Task.active_run_id.is_(None),
            ~exists().where(TaskHold.task_id == Task.id),
        )
        .order_by(Task.run_now_at, Task.id)
        .limit(limit)
    )
    return list(await session.scalars(stmt))


async def _outstanding(session: AsyncSession, target_id: uuid.UUID) -> bool:
    return bool(
        await session.scalar(
            select(func.count())
            .select_from(TaskHold)
            .where(TaskHold.kind == HoldKind.preempt.value, TaskHold.reason == f"{PREEMPT_REASON_PREFIX}{target_id}")
        )
    )


async def _preempt_for(sessionmaker: async_sessionmaker[AsyncSession], target_id: uuid.UUID, report: PreemptReport) -> None:
    try:
        async with transaction(sessionmaker) as session:
            if await _gate_reason(session) is not None or await _fits(session):
                return
            if await _outstanding(session, target_id):
                report.waiting += 1  # одна жертва на задачу; ждём ack освобождения
                return
            victim = await _pick_victim(session, target_id)
            if victim is None:
                report.waiting += 1
                return
            await tasks.preempt_task(
                session, victim.id, expected_revision=int_to_rev(victim.revision), for_task_id=target_id
            )
            report.preempted.append((str(victim.id), str(target_id)))
    except SwarmError as exc:
        if exc.code not in _RACE_CODES:
            raise
        report.waiting += 1


async def _release_done(sessionmaker: async_sessionmaker[AsyncSession], report: PreemptReport) -> None:
    """Жертвы, ради которых место уже занято (или задача снята), возвращаются в очередь."""
    async with transaction(sessionmaker) as session:
        holds = (
            await session.execute(
                select(TaskHold.task_id, TaskHold.hold_id, TaskHold.reason).where(
                    TaskHold.kind == HoldKind.preempt.value, TaskHold.reason.like(f"{PREEMPT_REASON_PREFIX}%")
                )
            )
        ).all()
    for victim_id, hold_id, reason in holds:
        try:
            target_id = uuid.UUID(reason.removeprefix(PREEMPT_REASON_PREFIX))
        except ValueError:
            continue
        try:
            async with transaction(sessionmaker) as session:
                target = await session.get(Task, target_id, populate_existing=True)
                waiting = target is not None and target.state == TaskState.queued.value and target.run_now_at is not None
                if waiting:
                    continue
                victim = await session.get(Task, victim_id, populate_existing=True)
                assert victim is not None
                await tasks.resume_task(
                    session, victim_id, expected_revision=int_to_rev(victim.revision), hold_id=hold_id
                )
                report.released.append(str(victim_id))
        except SwarmError as exc:
            if exc.code not in _RACE_CODES:
                raise


async def preempt_cycle(sessionmaker: async_sessionmaker[AsyncSession], *, limit: int = 5) -> PreemptReport:
    """Проход лидера: вытеснить ради меток «запустить сейчас» и вернуть жертв, чьё место уже занято."""
    report = PreemptReport()
    await _release_done(sessionmaker, report)
    async with transaction(sessionmaker) as session:
        targets = await _targets(session, limit)
    for target_id in targets:
        await _preempt_for(sessionmaker, target_id, report)
    return report


async def queue_block_reason(session: AsyncSession, *, task: Task | None = None) -> str:
    """Read-only snapshot, not admission: global gates/resources take precedence over role eligibility."""
    gate = await _gate_reason(session)
    if gate is not None:
        return gate
    if not await resources.executor_fits(session):
        return "resources"
    if task is not None and not role_supported(task.role, session.info.get(RUNTIME_ROLES_INFO)):
        return "unsupported_role"
    return "queue_order"


@database_errors
async def find_starving(
    session: AsyncSession, *, alert_after: timedelta = QUEUE_ALERT_AFTER, limit: int = 100
) -> list[uuid.UUID]:
    stmt = (
        select(Task.id)
        .where(
            Task.state == TaskState.queued.value,
            Task.active_run_id.is_(None),
            ~exists().where(TaskHold.task_id == Task.id),
            Task.queued_at < func.clock_timestamp() - alert_after,
            (Task.queue_alerted_at.is_(None)) | (Task.queue_alerted_at < Task.queued_at),
        )
        .order_by(Task.queued_at, Task.id)
        .limit(limit)
    )
    return list(await session.scalars(stmt))


async def alert_starving(
    sessionmaker: async_sessionmaker[AsyncSession], *, alert_after: timedelta = QUEUE_ALERT_AFTER, limit: int = 100
) -> list[StarvationAlert]:
    """Одно уведомление на эпизод ожидания (новая постановка в очередь начинает новый). Причина — грубая: пауза, сеть,
    ресурсы или порядок очереди."""
    async with transaction(sessionmaker) as session:
        ids = await find_starving(session, alert_after=alert_after, limit=limit)
    alerts: list[StarvationAlert] = []
    for task_id in ids:
        try:
            async with transaction(sessionmaker) as session:
                _, rows = await tasks._lock_task_tree(session, task_id)
                task = rows[task_id]
                now = await db_now(session)
                still = (
                    task.state == TaskState.queued.value
                    and task.active_run_id is None
                    and task.queued_at < now - alert_after
                    and (task.queue_alerted_at is None or task.queue_alerted_at < task.queued_at)
                    and not await session.scalar(
                        select(func.count()).select_from(TaskHold).where(TaskHold.task_id == task.id)
                    )
                )
                if not still:
                    continue
                reason = await queue_block_reason(session, task=task)
                task.queue_alerted_at = now
                task.revision += 1
                task.updated_at = now
                await tasks._emit_task(session, "task.queue_alerted", task, payload={"reason": reason})
                await session.flush()
                alerts.append(StarvationAlert(str(task_id), reason))
        except SwarmError as exc:
            if exc.code not in _RACE_CODES:
                raise
    return alerts
