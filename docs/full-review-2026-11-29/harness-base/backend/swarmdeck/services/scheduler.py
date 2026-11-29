"""ORCH-09: планировщик только согласованных jobs (реестр — `dontdo/guards/scheduler.py`).

Слот выполняется не более одного раза: его занимает запись `scheduler_runs` с уникальным `(job_id, schedule_revision, due_at)`,
а `last_due_at` сдвигается в той же транзакции. Пропущенные слоты сводятся в один catch-up. Пока система на паузе (СТОП, restore)
слоты не занимаются и остаются «просроченными» до снятия паузы; сетевой job ждёт ещё и готовности сети. Сам обработчик job'а
проходит обычные гейты бюджета и СТОП (планировщик их не обходит и не заменяет). Упавший посреди запуска слот не повторяется:
запись остаётся `claimed`, позже — `unknown`."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dontdo.guards.base import GuardViolation
from dontdo.guards.scheduler import DEFAULT_DISABLED_JOBS, validate_job_name
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import SystemControl
from swarmdeck.core.models.scheduler import SchedulerJobRow, SchedulerRunRow
from swarmdeck.services import readiness
from swarmdeck.services.common import db_now, load_singleton
from swarmdeck.services.schedule import (
    Occurrence,
    ScheduleError,
    latest_due,
    parse_schedule,
    upcoming,
)
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError, error_from_guard

log = logging.getLogger("swarmdeck.scheduler")

STALE_CLAIM = timedelta(hours=1)


@dataclass(frozen=True)
class JobView:
    job_id: uuid.UUID
    job_key: str
    name: str
    subject: str | None
    schedule: dict[str, Any]
    enabled: bool
    revision: int


Handler = Callable[[JobView, datetime], Awaitable[str | None]]


@dataclass(frozen=True)
class JobSpec:
    handler: Handler
    needs_network: bool = False  # такой job ждёт готовности сети (C14); локальные работают и без неё


@dataclass
class SchedulerReport:
    gated: str | None = None  # paused | no_authority
    succeeded: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    postponed: list[str] = field(default_factory=list)  # сетевой job при неготовой сети
    stale: int = 0


def _view(row: SchedulerJobRow) -> JobView:
    return JobView(row.job_id, row.job_key, row.name, row.subject, dict(row.schedule), row.enabled, row.revision)


def _parse(schedule: Any):
    try:
        return parse_schedule(schedule)
    except ScheduleError as exc:
        raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field=exc.field, code="invalid")]) from None


def preview_schedule(schedule: Any, after: datetime, count: int = 5) -> list[Occurrence]:
    """Редактор расписания показывает следующие слоты (UTC и местное время) и пометки пропуска/неоднозначности до сохранения."""
    return upcoming(_parse(schedule), after, count)


async def create_job(
    session: AsyncSession,
    *,
    name: str,
    schedule: Mapping[str, Any],
    subject: str | None = None,
    enabled: bool | None = None,
) -> JobView:
    try:
        validate_job_name(name)
    except GuardViolation as exc:
        raise error_from_guard(exc) from None
    if subject is not None and not (0 < len(subject) <= 128 and subject.isprintable()):
        raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="subject", code="invalid")])
    _parse(schedule)
    now = await db_now(session)
    values = {
        "job_id": uuid.uuid4(),
        "job_key": name if subject is None else f"{name}:{subject}",
        "name": name,
        "subject": subject,
        "schedule": dict(schedule),
        "enabled": (name not in DEFAULT_DISABLED_JOBS) if enabled is None else enabled,
        "revision": 1,
        "last_due_at": now,  # слоты до создания не догоняются
    }
    created = await session.scalar(
        pg_insert(SchedulerJobRow).values(**values).on_conflict_do_nothing(index_elements=["job_key"]).returning(SchedulerJobRow.job_id)
    )
    if created is None:
        raise SwarmError(ErrorCode.state_conflict)
    return JobView(values["job_id"], values["job_key"], name, subject, values["schedule"], values["enabled"], 1)


async def _locked(session: AsyncSession, job_id: uuid.UUID, expected_revision: int) -> SchedulerJobRow:
    row = await session.scalar(
        select(SchedulerJobRow).where(SchedulerJobRow.job_id == job_id).with_for_update().execution_options(populate_existing=True)
    )
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    if row.revision != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=str(row.revision))
    return row


async def update_schedule(
    session: AsyncSession, job_id: uuid.UUID, *, expected_revision: int, schedule: Mapping[str, Any]
) -> JobView:
    _parse(schedule)
    row = await _locked(session, job_id, expected_revision)
    row.schedule, row.revision, row.last_due_at = dict(schedule), row.revision + 1, await db_now(session)
    await session.flush()
    return _view(row)


async def set_enabled(session: AsyncSession, job_id: uuid.UUID, *, expected_revision: int, enabled: bool) -> JobView:
    row = await _locked(session, job_id, expected_revision)
    if row.enabled == enabled:
        return _view(row)
    row.enabled, row.revision = enabled, row.revision + 1
    if enabled:
        row.last_due_at = await db_now(session)  # слоты за время выключения не догоняются
    await session.flush()
    return _view(row)


async def find_job(session: AsyncSession, job_key: str) -> JobView | None:
    row = await session.scalar(select(SchedulerJobRow).where(SchedulerJobRow.job_key == job_key).execution_options(populate_existing=True))
    return None if row is None else _view(row)


async def list_jobs(session: AsyncSession) -> list[JobView]:
    return [_view(row) for row in await session.scalars(select(SchedulerJobRow).order_by(SchedulerJobRow.job_key))]


@dataclass(frozen=True)
class JobStatus:
    job: JobView
    last_status: str | None
    last_detail: str | None
    last_due_at: datetime | None
    last_finished_at: datetime | None


async def list_status(session: AsyncSession) -> list[JobStatus]:
    """Задачи расписания и итог последнего запуска каждой (для владельца: работает ли бэкап, очистка, проверка восстановления)."""
    jobs = list(await session.scalars(select(SchedulerJobRow).order_by(SchedulerJobRow.name, SchedulerJobRow.job_key)))
    latest = {
        run.job_id: run
        for run in await session.scalars(
            select(SchedulerRunRow).ext(distinct_on(SchedulerRunRow.job_id)).order_by(SchedulerRunRow.job_id, SchedulerRunRow.due_at.desc())
        )
    }
    result = []
    for row in jobs:
        run = latest.get(row.job_id)
        result.append(JobStatus(_view(row), None if run is None else run.status, None if run is None else run.detail,
                                None if run is None else run.due_at, None if run is None else run.finished_at))
    return result


async def _mark_stale(session: AsyncSession) -> int:
    done = await session.scalars(
        update(SchedulerRunRow)
        .where(SchedulerRunRow.status == "claimed", SchedulerRunRow.claimed_at < (await db_now(session)) - STALE_CLAIM)
        .values(status="unknown", detail="процесс не вернул исход", finished_at=await db_now(session))
        .returning(SchedulerRunRow.run_id)
    )
    return len(list(done))


async def _claim(session: AsyncSession, job_id: uuid.UUID) -> tuple[JobView, uuid.UUID, datetime] | None:
    row = await session.scalar(
        select(SchedulerJobRow)
        .where(SchedulerJobRow.job_id == job_id, SchedulerJobRow.enabled.is_(True))
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if row is None:
        return None
    due = latest_due(parse_schedule(row.schedule), row.last_due_at, await db_now(session))
    if due is None:
        return None
    run_id = uuid.uuid4()
    inserted = await session.scalar(
        pg_insert(SchedulerRunRow)
        .values(run_id=run_id, job_id=row.job_id, schedule_revision=row.revision, due_at=due, status="claimed")
        .on_conflict_do_nothing(constraint="uq_scheduler_runs_slot")
        .returning(SchedulerRunRow.run_id)
    )
    row.last_due_at = due
    return (_view(row), run_id, due) if inserted is not None else None


async def tick(sessionmaker: async_sessionmaker[AsyncSession], registry: Mapping[str, JobSpec]) -> SchedulerReport:
    """Один проход: занять наступившие слоты и выполнить обработчики. Безопасен к параллельным вызовам."""
    report = SchedulerReport()
    async with transaction(sessionmaker) as session:
        report.stale = await _mark_stale(session)
        control = await load_singleton(session, SystemControl)
        if control.paused or not control.dispatch_ready:
            report.gated = "paused" if control.paused else "no_authority"
            return report
        network_ready = (await readiness.evaluate(session)).valid
        candidates = [
            (job_id, name)
            for job_id, name in (await session.execute(select(SchedulerJobRow.job_id, SchedulerJobRow.name).where(SchedulerJobRow.enabled.is_(True)))).all()
            if name in registry
        ]
    for job_id, name in candidates:
        spec = registry[name]
        if spec.needs_network and not network_ready:
            report.postponed.append(name)
            continue
        async with transaction(sessionmaker) as session:
            claimed = await _claim(session, job_id)
        if claimed is None:
            continue
        job, run_id, due = claimed
        status, detail = "succeeded", None
        try:
            detail = await spec.handler(job, due)
        except Exception as exc:  # noqa: BLE001 — сбой job'а не должен ронять цикл; в журнал идёт только тип ошибки
            status, detail = "failed", type(exc).__name__
            log.warning("job %s: слот %s не выполнен (%s)", job.job_key, due.isoformat(), detail)
        async with transaction(sessionmaker) as session:
            await session.execute(
                update(SchedulerRunRow)
                .where(SchedulerRunRow.run_id == run_id)
                .values(status=status, detail=detail[:500] if detail else None, finished_at=await db_now(session))
            )
        (report.succeeded if status == "succeeded" else report.failed).append(job.job_key)
    return report
