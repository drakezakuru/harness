"""Watchdog (ORCH-06, T15/T16/T18): наблюдение за зависшими запусками и таймаут задачи.

`hung` — НАБЛЮДЕНИЕ, а не состояние: задача остаётся `running`, новых полномочий не получает и паузу не обходит;
решение («Пнуть / Снять») принимает владелец. Метка ставится один раз (повторные проходы её не трогают), снимает её
вернувшийся heartbeat. Таймаут — другое: через `task_timeout` активная попытка получает терминальный `failed(timeout)`.
Ожидающие (`waiting`) и приостановленные задачи не сканируются: это не зависание. Каждая задача — отдельная транзакция.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import AgentRun, Task
from swarmdeck.services import tasks
from swarmdeck.services.common import database_errors
from swarmdeck.wire.enums import TaskState, Watchdog
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import int_to_rev

log = logging.getLogger("swarmdeck.watchdog")

HANG_TIMEOUT = timedelta(minutes=10)
TASK_TIMEOUT = timedelta(hours=2)
SCAN_LIMIT = 100
TIMEOUT_REASON = "timeout"

_ACTIVE = (TaskState.starting.value, TaskState.running.value)


@dataclass(frozen=True)
class Watched:
    task_id: str
    revision: str


@dataclass
class WatchdogReport:
    hung: list[str] = field(default_factory=list)
    timed_out: list[str] = field(default_factory=list)
    skipped: int = 0


def _active_runs():
    return select(Task.id, Task.revision).join(AgentRun, AgentRun.run_id == Task.active_run_id).where(
        Task.state.in_(_ACTIVE)
    )


@database_errors
async def find_timed_out(
    session: AsyncSession, *, task_timeout: timedelta = TASK_TIMEOUT, limit: int = SCAN_LIMIT
) -> list[Watched]:
    """Активная попытка идёт дольше `task_timeout` (от выдачи run); каждая новая попытка начинает отсчёт заново."""
    stmt = (
        _active_runs()
        .where(AgentRun.issued_at < func.clock_timestamp() - task_timeout)
        .order_by(AgentRun.issued_at, Task.id)
        .limit(limit)
    )
    return [Watched(str(row.id), int_to_rev(row.revision)) for row in (await session.execute(stmt)).all()]


@database_errors
async def find_hung(
    session: AsyncSession, *, hang_timeout: timedelta = HANG_TIMEOUT, limit: int = SCAN_LIMIT
) -> list[Watched]:
    """Нет heartbeat дольше `hang_timeout` (для ещё не стартовавшего — от выдачи run) и метки `hung` ещё нет."""
    last_sign = func.coalesce(AgentRun.last_heartbeat_at, AgentRun.issued_at)
    stmt = (
        _active_runs()
        .where(Task.watchdog == Watchdog.ok.value, last_sign < func.clock_timestamp() - hang_timeout)
        .order_by(last_sign, Task.id)
        .limit(limit)
    )
    return [Watched(str(row.id), int_to_rev(row.revision)) for row in (await session.execute(stmt)).all()]


async def scan(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    hang_timeout: timedelta = HANG_TIMEOUT,
    task_timeout: timedelta = TASK_TIMEOUT,
    limit: int = SCAN_LIMIT,
) -> WatchdogReport:
    """Один проход. Таймаут главнее наблюдения: задача, просрочившая оба порога, сразу `failed`, а не `hung`."""
    report = WatchdogReport()
    async with transaction(sessionmaker) as session:
        expired = await find_timed_out(session, task_timeout=task_timeout, limit=limit)
        hung = await find_hung(session, hang_timeout=hang_timeout, limit=limit)
    expired_ids = {item.task_id for item in expired}

    for item in expired:
        if await _apply(sessionmaker, tasks.fail_task, item, reason=TIMEOUT_REASON):
            report.timed_out.append(item.task_id)
        else:
            report.skipped += 1
    for item in hung:
        if item.task_id in expired_ids:
            continue
        if await mark_hung(sessionmaker, item, hang_timeout=hang_timeout):
            report.hung.append(item.task_id)
        else:
            report.skipped += 1
    return report


async def mark_hung(
    sessionmaker: async_sessionmaker[AsyncSession], item: Watched, *, hang_timeout: timedelta = HANG_TIMEOUT
) -> bool:
    """Метка `hung` с перепроверкой под блокировкой run: heartbeat не меняет ревизию задачи, и CAS по ней не заметит живой
    пульс, пришедший между выбором кандидата и записью."""
    try:
        async with transaction(sessionmaker) as session:
            task = await session.get(Task, uuid.UUID(item.task_id), populate_existing=True)
            if task is None or task.active_run_id is None or task.state not in _ACTIVE:
                return False
            last_sign = func.coalesce(AgentRun.last_heartbeat_at, AgentRun.issued_at)
            still = await session.scalar(
                select(AgentRun.run_id)
                .where(AgentRun.run_id == task.active_run_id, last_sign < func.clock_timestamp() - hang_timeout)
                .with_for_update()
            )
            if still is None:
                return False  # пульс вернулся
            await tasks.set_watchdog(session, item.task_id, expected_revision=item.revision, watchdog=Watchdog.hung)
    except SwarmError as exc:
        if exc.code in (ErrorCode.stale_revision, ErrorCode.state_conflict, ErrorCode.not_found):
            return False
        raise
    return True


async def _apply(sessionmaker: async_sessionmaker[AsyncSession], action, item: Watched, **kwargs) -> bool:
    """Применить решение к одной задаче; её успели изменить (revision/состояние) — пропуск до следующего прохода."""
    try:
        async with transaction(sessionmaker) as session:
            await action(session, item.task_id, expected_revision=item.revision, **kwargs)
    except SwarmError as exc:
        if exc.code in (ErrorCode.stale_revision, ErrorCode.state_conflict, ErrorCode.not_found):
            return False
        raise
    return True
