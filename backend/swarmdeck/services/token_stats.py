"""Токены без цен: по дням, по часам, по ролям, по агентам и по моделям, плюс фильтры (роль/модель/день) и КПД находок/источников (P16).

Источник — `usage_settlements` (по итогу вызова). Роль и агент берутся из задачи события; суб-агенты (дети) отдельными строками,
у каждого — корень дерева. Часы и дни — в часовом поясе владельца (смещение в минутах)."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.core import AgentName, ExternalOperation, Task
from swarmdeck.core.models.feeds import FeedItemRow, InfoFeed
from swarmdeck.core.models.findings import EvidenceRow, FindingEvidenceRow, FindingRow
from swarmdeck.core.models.usage import UsageEventRow, UsageSettlement
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

MAX_DAYS = 90
MAX_HOURS = 168
TOP_AGENTS = 50
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_IN, _OUT, _CACHE = UsageSettlement.tokens_in, UsageSettlement.tokens_out, UsageSettlement.cache_read_tokens


def _sums() -> list[Any]:
    return [
        func.coalesce(func.sum(_IN), 0).label("tokens_in"),
        func.coalesce(func.sum(_OUT), 0).label("tokens_out"),
        func.coalesce(func.sum(_CACHE), 0).label("cache_read"),
        func.count().label("calls"),
    ]


def _row(r: Any, **extra: Any) -> dict[str, Any]:
    tin, tout = int(r.tokens_in), int(r.tokens_out)
    return {**extra, "tokens_in": tin, "tokens_out": tout, "total": tin + tout, "cache_read": int(r.cache_read), "calls": int(r.calls)}


def _bad(field: str) -> SwarmError:
    return SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field=field, code="invalid")])


def _local(offset_minutes: int):
    return UsageSettlement.occurred_at + func.make_interval(0, 0, 0, 0, 0, offset_minutes)


def _segment_where(role: str | None, model: str | None) -> list[Any]:
    cond: list[Any] = []
    if role:
        if len(role) > 40:
            raise _bad("role")
        cond.append(Task.role == role)
    if model:
        if len(model) > 120:
            raise _bad("model")
        if model == "—":
            cond.append(UsageSettlement.model.is_(None))
        else:
            cond.append(UsageSettlement.model == model)
    return cond


def _day_bounds_utc(date_str: str, offset_minutes: int) -> tuple[datetime, datetime]:
    if not _DATE_RE.fullmatch(date_str):
        raise _bad("date")
    try:
        local_day = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError:
        raise _bad("date") from None
    start_utc = local_day - timedelta(minutes=offset_minutes)
    return start_utc, start_utc + timedelta(days=1)


async def token_report(
    session: AsyncSession,
    *,
    days: int = 7,
    hours: int = 24,
    utc_offset_minutes: int = 0,
    role: str | None = None,
    model: str | None = None,
    date: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    if not 1 <= days <= MAX_DAYS:
        raise _bad("days")
    if not 1 <= hours <= MAX_HOURS:
        raise _bad("hours")
    if not -14 * 60 <= utc_offset_minutes <= 14 * 60:
        raise _bad("utc_offset_minutes")
    seg_cond = _segment_where(role, model)
    now = now or datetime.now(UTC)
    local = _local(utc_offset_minutes)
    local_now = now + timedelta(minutes=utc_offset_minutes)

    if date:
        win_start_utc, win_end_utc = _day_bounds_utc(date, utc_offset_minutes)
        day_start = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=UTC)
        day_stop = day_start
        hour_start = day_start
        hour_stop = day_start + timedelta(hours=23)
    else:
        day_start = (local_now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
        day_stop = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        hour_start = (local_now - timedelta(hours=hours - 1)).replace(minute=0, second=0, microsecond=0)
        hour_stop = local_now.replace(minute=0, second=0, microsecond=0)
        win_start_utc = min(day_start, hour_start) - timedelta(minutes=utc_offset_minutes)
        win_end_utc = now

    base = select(*_sums()).join(UsageEventRow, UsageEventRow.attempt_id == UsageSettlement.attempt_id)
    if role:
        base = base.join(Task, Task.id == UsageEventRow.task_id)

    async def bucketed(unit: str, start: datetime, stop: datetime) -> list[dict[str, Any]]:
        bucket = func.date_trunc(unit, local).label("b")
        start_utc = start - timedelta(minutes=utc_offset_minutes)
        end_utc = (stop + (timedelta(days=1) if unit == "day" else timedelta(hours=1))) - timedelta(minutes=utc_offset_minutes)
        rows = (await session.execute(
            base.add_columns(bucket)
            .where(UsageSettlement.occurred_at >= start_utc, UsageSettlement.occurred_at < min(end_utc, now + timedelta(seconds=1)), *seg_cond)
            .group_by(bucket).order_by(bucket)
        )).all()
        by_key = {r.b.replace(tzinfo=None): r for r in rows}
        step = timedelta(days=1) if unit == "day" else timedelta(hours=1)
        out = []
        cur = start.replace(tzinfo=None)
        stop_naive = stop.replace(tzinfo=None)
        while cur <= stop_naive:
            r = by_key.get(cur)
            label = cur.strftime("%Y-%m-%d") if unit == "day" else cur.strftime("%Y-%m-%d %H:00")
            out.append(_row(r, bucket=label) if r is not None else {"bucket": label, "tokens_in": 0, "tokens_out": 0, "total": 0, "cache_read": 0, "calls": 0})
            cur += step
        return out

    by_day = await bucketed("day", day_start, day_stop)
    by_hour = await bucketed("hour", hour_start, hour_stop)
    window = [UsageSettlement.occurred_at >= win_start_utc, UsageSettlement.occurred_at <= win_end_utc, *seg_cond]

    base_with_task = (
        select(*_sums())
        .join(UsageEventRow, UsageEventRow.attempt_id == UsageSettlement.attempt_id)
        .join(Task, Task.id == UsageEventRow.task_id)
    )
    role_rows = (await session.execute(
        base_with_task.add_columns(Task.role).where(*window).group_by(Task.role)
        .order_by(func.sum(func.coalesce(_IN, 0) + func.coalesce(_OUT, 0)).desc())
    )).all()
    model_rows = (await session.execute(
        base.add_columns(UsageSettlement.model).where(*window).group_by(UsageSettlement.model)
        .order_by(func.sum(func.coalesce(_IN, 0) + func.coalesce(_OUT, 0)).desc()).limit(30)
    )).all()
    agent_rows = (await session.execute(
        base_with_task.add_columns(Task.id, Task.role, Task.state, Task.depth, Task.root_id, Task.goal, AgentName.name)
        .outerjoin(AgentName, AgentName.task_id == Task.id).where(*window)
        .group_by(Task.id, AgentName.name)
        .order_by(func.sum(func.coalesce(_IN, 0) + func.coalesce(_OUT, 0)).desc()).limit(TOP_AGENTS)
    )).all()

    totals = (await session.execute(base.where(*window))).one()
    eff = await finding_efficiency(session, since=win_start_utc, until=win_end_utc)
    return {
        "utc_offset_minutes": utc_offset_minutes, "days": days, "hours": hours,
        "role": role, "model": model, "date": date,
        "totals": _row(totals), "by_day": by_day, "by_hour": by_hour,
        "by_role": [_row(r, role=r.role) for r in role_rows],
        "by_model": [_row(r, model=r.model or "—") for r in model_rows],
        "by_agent": [
            _row(r, task_id=str(r.id), name=r.name, role=r.role, state=r.state, depth=r.depth, root_id=str(r.root_id), goal=" ".join(r.goal.split())[:100])
            for r in agent_rows
        ],
        "efficiency": eff,
    }


async def finding_efficiency(
    session: AsyncSession, *, since: datetime, until: datetime
) -> dict[str, Any]:
    """P16: цена одной находки в токенах/вызовах и КПД источников информации."""
    finder_totals = (await session.execute(
        select(*_sums())
        .join(UsageEventRow, UsageEventRow.attempt_id == UsageSettlement.attempt_id)
        .join(Task, Task.id == UsageEventRow.task_id)
        .where(
            UsageSettlement.occurred_at >= since,
            UsageSettlement.occurred_at <= until,
            Task.role.in_(("finder", "researcher")),
        )
    )).one()
    finder_tokens = int(finder_totals.tokens_in) + int(finder_totals.tokens_out)
    finder_calls = int(finder_totals.calls)

    findings_count = int(await session.scalar(
        select(func.count()).select_from(FindingRow).where(FindingRow.created_at >= since, FindingRow.created_at <= until)
    ) or 0)
    verified_count = int(await session.scalar(
        select(func.count()).select_from(FindingRow).where(
            FindingRow.created_at >= since, FindingRow.created_at <= until, FindingRow.verification_status == "confirmed_terms"
        )
    ) or 0)

    # Токены по конкретным находкам (через задачу, создавшую доказательство находки)
    per_finding_rows = (await session.execute(
        select(
            FindingRow.finding_id,
            FindingRow.status,
            FindingRow.verification_status,
            func.coalesce(func.sum(_IN), 0).label("tokens_in"),
            func.coalesce(func.sum(_OUT), 0).label("tokens_out"),
            func.coalesce(func.sum(_CACHE), 0).label("cache_read"),
            func.count(UsageSettlement.attempt_id).label("calls"),
        )
        .join(FindingEvidenceRow, FindingEvidenceRow.finding_id == FindingRow.finding_id)
        .join(EvidenceRow, EvidenceRow.evidence_id == FindingEvidenceRow.evidence_id)
        .join(ExternalOperation, ExternalOperation.operation_id == EvidenceRow.operation_id)
        .outerjoin(UsageEventRow, UsageEventRow.task_id == ExternalOperation.task_id)
        .outerjoin(UsageSettlement, UsageSettlement.attempt_id == UsageEventRow.attempt_id)
        .where(FindingRow.created_at >= since, FindingRow.created_at <= until)
        .group_by(FindingRow.finding_id)
        .order_by(FindingRow.created_at.desc())
        .limit(20)
    )).all()

    # КПД источников: сколько записей собрано за окно
    feed_rows = (await session.execute(
        select(InfoFeed.id, InfoFeed.title, InfoFeed.platform, InfoFeed.health, func.count(FeedItemRow.id))
        .outerjoin(FeedItemRow, (FeedItemRow.feed_id == InfoFeed.id) & (FeedItemRow.fetched_at >= since) & (FeedItemRow.fetched_at <= until))
        .group_by(InfoFeed.id)
        .order_by(func.count(FeedItemRow.id).desc())
        .limit(20)
    )).all()
    total_feed_items = sum(int(r[4]) for r in feed_rows)

    return {
        "finder_tokens": finder_tokens,
        "finder_calls": finder_calls,
        "findings_count": findings_count,
        "verified_count": verified_count,
        "tokens_per_finding": round(finder_tokens / findings_count) if findings_count > 0 else None,
        "calls_per_finding": round(finder_calls / findings_count, 1) if findings_count > 0 else None,
        "tokens_per_feed_item": round(finder_tokens / total_feed_items) if total_feed_items > 0 else None,
        "by_finding": [
            {
                "finding_id": str(r.finding_id),
                "status": r.status,
                "verification_status": r.verification_status,
                "tokens_in": int(r.tokens_in),
                "tokens_out": int(r.tokens_out),
                "total": int(r.tokens_in) + int(r.tokens_out),
                "cache_read": int(r.cache_read),
                "calls": int(r.calls),
            }
            for r in per_finding_rows
        ],
        "by_source": [
            {
                "feed_id": str(r[0]),
                "title": r[1],
                "platform": r[2],
                "health": r[3],
                "items": int(r[4]),
                "share_pct": round((int(r[4]) / total_feed_items) * 100, 1) if total_feed_items > 0 else 0.0,
            }
            for r in feed_rows
        ],
    }


ACTIVITY_DAYS = 365


async def activity_report(
    session: AsyncSession,
    *,
    days: int = ACTIVITY_DAYS,
    utc_offset_minutes: int = 0,
    role: str | None = None,
    model: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Данные для тепловой карты: токены и вызовы по дням (с фильтром по роли/модели), показатели и серии активных дней."""
    from swarmdeck.core.models.journal import SessionRun

    if not 7 <= days <= 730:
        raise _bad("days")
    if not -14 * 60 <= utc_offset_minutes <= 14 * 60:
        raise _bad("utc_offset_minutes")
    seg_cond = _segment_where(role, model)
    now = now or datetime.now(UTC)
    local_now = (now + timedelta(minutes=utc_offset_minutes)).replace(tzinfo=None)
    first = (local_now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    bucket = func.date_trunc("day", _local(utc_offset_minutes)).label("day")

    stmt = select(*_sums(), bucket)
    if role:
        stmt = stmt.join(UsageEventRow, UsageEventRow.attempt_id == UsageSettlement.attempt_id).join(Task, Task.id == UsageEventRow.task_id)
    rows = (await session.execute(
        stmt.where(UsageSettlement.occurred_at >= first - timedelta(minutes=utc_offset_minutes), UsageSettlement.occurred_at <= now, *seg_cond)
        .group_by(bucket).order_by(bucket)
    )).all()
    daily = [{"date": r.day.strftime("%Y-%m-%d"), "total": int(r.tokens_in) + int(r.tokens_out), "calls": int(r.calls)} for r in rows]
    active = {d["date"] for d in daily if d["total"] > 0}

    longest = current = run = 0
    cursor = first
    today = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    while cursor <= today:
        run = run + 1 if cursor.strftime("%Y-%m-%d") in active else 0
        longest = max(longest, run)
        cursor += timedelta(days=1)
    # текущая серия: заканчивается сегодня или вчера (сегодня ещё может не начаться)
    probe = today if today.strftime("%Y-%m-%d") in active else today - timedelta(days=1)
    while probe >= first and probe.strftime("%Y-%m-%d") in active:
        current += 1
        probe -= timedelta(days=1)

    session_stmt = select(func.max(func.extract("epoch", SessionRun.finished_at - SessionRun.started_at))).where(SessionRun.finished_at.is_not(None))
    if role:
        session_stmt = session_stmt.join(Task, Task.id == SessionRun.task_id).where(Task.role == role)
    longest_session = await session.scalar(session_stmt)

    # Доступные роли и модели за год для выпадающих списков фильтра
    roles_available = list(await session.scalars(
        select(Task.role).join(UsageEventRow, UsageEventRow.task_id == Task.id)
        .join(UsageSettlement, UsageSettlement.attempt_id == UsageEventRow.attempt_id)
        .where(UsageSettlement.occurred_at >= first - timedelta(minutes=utc_offset_minutes))
        .group_by(Task.role).order_by(func.sum(func.coalesce(_IN, 0) + func.coalesce(_OUT, 0)).desc())
    ))
    models_available = [
        m or "—" for m in await session.scalars(
            select(UsageSettlement.model)
            .where(UsageSettlement.occurred_at >= first - timedelta(minutes=utc_offset_minutes))
            .group_by(UsageSettlement.model).order_by(func.sum(func.coalesce(_IN, 0) + func.coalesce(_OUT, 0)).desc()).limit(40)
        )
    ]

    total = sum(d["total"] for d in daily)
    return {
        "first_day": first.strftime("%Y-%m-%d"), "last_day": today.strftime("%Y-%m-%d"), "utc_offset_minutes": utc_offset_minutes,
        "role": role, "model": model,
        "available_roles": roles_available,
        "available_models": models_available,
        "days": daily,
        "stats": {
            "total_tokens": total, "peak_day_tokens": max((d["total"] for d in daily), default=0), "total_calls": sum(d["calls"] for d in daily),
            "longest_session_seconds": int(longest_session or 0), "current_streak_days": current, "longest_streak_days": longest,
        },
    }
