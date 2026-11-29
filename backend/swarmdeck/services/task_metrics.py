"""Метрики задач (L8-METRICS): pass@1, цена решения, токены, wall-clock, доля координации.

Каждая задача при терминальном переходе (done/failed/cancelled) пишет одну строку `task_metrics`:
steps, tokens_in/out, cost_usd, wall_clock_sec, coordination_sec (ожидание в очереди + хендофф-ожидания),
artifact_bytes. Запись идёт и для неуспешных задач — иначе агрегаты страдали бы выжившим bias.

Срезы для панели считаются SQL-агрегатами по `task_metrics`: по классу задачи, по модели,
по классу+модели и сравнение режимов single/multi на одном классе (`compare_modes` собирает
из SQL-срезов пару single/multi с дельтами). Класс задачи — `params.class` (если задан), иначе роль.
Режим multi — задача породила детей; single — работала одна. pass@1 — доля решённых среди задач
первой попытки (без ретраев). Неизвестные токены/цена остаются NULL и честно считаются в агрегатах
(`tokens_unknown_tasks`, `cost_unknown_tasks`), выдуманных нулей нет.

Точки подключения: `services/tasks.py` (finish_task/fail_task/cancel_task) и `services/leases.py`
(recover_lost_run, исходы запуска) вызывают `record_task_metrics`; читает `api/routes/task_metrics.py`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.artifacts import ArtifactRow
from swarmdeck.core.models.core import AgentRun, Task, TaskWait
from swarmdeck.core.models.royal import AgentEvent
from swarmdeck.core.models.task_metrics import TaskMetricsRow
from swarmdeck.core.models.usage import UsageEventRow, UsageSettlement
from swarmdeck.wire.enums import TERMINAL_TASK_STATES
from swarmdeck.wire.types import format_time

SCHEMA_VERSION = "0.1"
DEFAULT_WINDOW_DAYS = 30
MAX_WINDOW_DAYS = 366
CLASS_MAX_LEN = 64
SUCCESS_OUTCOMES = frozenset({"completed", "partial"})
METRIC_SUCCESS_OUTCOMES = frozenset({"completed"})
GROUPINGS = ("class", "model", "class_mode", "class_model")
COMPARISON_FIELDS = (
    "tasks", "solved", "pass_at_1", "cost_per_solved_usd", "tokens_in_total",
    "tokens_out_total", "wall_clock_avg_sec", "coordination_avg_sec",
    "coordination_share", "artifact_bytes_total",
)
MODE_SUMMARY_FIELDS = (*COMPARISON_FIELDS, "cost_unknown_tasks", "tokens_unknown_tasks")
_COVERAGE_FIELDS = {
    "cost_per_solved_usd": "cost_unknown_tasks",
    "tokens_in_total": "tokens_unknown_tasks",
    "tokens_out_total": "tokens_unknown_tasks",
}


def is_partial_metric(row: Mapping[str, Any], field: str) -> bool:
    coverage = _COVERAGE_FIELDS.get(field)
    return coverage is not None and bool(row.get(coverage))


def task_class_of(params: Mapping[str, Any] | None, role: str) -> str:
    """Класс задачи: явный `params.class`, иначе роль. Мусорный класс роль не подменяет."""
    value = params.get("class") if isinstance(params, Mapping) else None
    if isinstance(value, str) and value.strip():
        return value.strip()[:CLASS_MAX_LEN]
    return role


def mode_of(children: int) -> str:
    """Режим выполнения: multi — задача породила хотя бы одного ребёнка, иначе single."""
    return "multi" if children > 0 else "single"


def coordination_seconds(
    *,
    created_at: datetime,
    finished_at: datetime,
    first_run_started_at: datetime | None,
    waits: Iterable[tuple[datetime, datetime | None]],
) -> float:
    """Секунды координации (не работы): ожидание в очереди до первого запуска + хендофф-ожидания
    (`task_waits`: вопрос владельцу, дети, сверка). Не начавшаяся задача всё время ждала.
    Пересечения учитываются один раз; интервалы обрезаются по жизни задачи."""
    if finished_at <= created_at:
        return 0.0
    if first_run_started_at is None:
        return (finished_at - created_at).total_seconds()
    intervals = [(created_at, min(first_run_started_at, finished_at))]
    intervals.extend(
        (max(wait_created, created_at), min(satisfied_at or finished_at, finished_at))
        for wait_created, satisfied_at in waits
    )
    seconds = 0.0
    counted_until = created_at
    for start, end in sorted(intervals):
        uncovered_start = max(start, counted_until)
        if end > uncovered_start:
            seconds += (end - uncovered_start).total_seconds()
            counted_until = end
    return seconds


def summarize(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Чистая сводка группы из SQL-агрегатов: производные доли с честным None при нулевом знаменателе."""
    tasks = int(raw["tasks"])
    solved = int(raw["solved"])
    solved_known = int(raw.get("solved_cost_known", solved))
    failed = int(raw["failed"])
    cancelled = int(raw["cancelled"])
    first_attempts = int(raw["first_attempts"])
    solved_first = int(raw["solved_first"])
    decided = solved + failed
    cost_total = raw["cost_total_usd"]
    wall_total = float(raw["wall_clock_total_sec"] or 0.0)
    coordination_total = float(raw["coordination_total_sec"] or 0.0)
    return {
        "tasks": tasks,
        "solved": solved,
        "failed": failed,
        "cancelled": cancelled,
        "first_attempts": first_attempts,
        "solved_first": solved_first,
        "pass_at_1": round(solved_first / first_attempts, 4) if first_attempts else None,
        "success_rate": round(solved / decided, 4) if decided else None,
        "cost_total_usd": round(float(cost_total), 6) if cost_total is not None else None,
        "cost_known_tasks": int(raw["cost_known_tasks"]),
        "cost_unknown_tasks": tasks - int(raw["cost_known_tasks"]),
        "cost_per_solved_usd": (
            round(float(cost_total) / solved_known, 6) if cost_total is not None and solved_known else None
        ),
        "tokens_in_total": int(raw["tokens_in_total"]) if raw["tokens_in_total"] is not None else None,
        "tokens_out_total": int(raw["tokens_out_total"]) if raw["tokens_out_total"] is not None else None,
        "tokens_unknown_tasks": int(raw["tokens_unknown_tasks"]),
        "usage_calls_total": int(raw["usage_calls_total"] or 0),
        "wall_clock_avg_sec": round(float(raw["wall_clock_avg_sec"]), 3) if raw["wall_clock_avg_sec"] is not None else None,
        "coordination_avg_sec": round(float(raw["coordination_avg_sec"]), 3) if raw["coordination_avg_sec"] is not None else None,
        "coordination_share": round(coordination_total / wall_total, 4) if wall_total > 0 else None,
        "artifact_bytes_total": int(raw["artifact_bytes_total"] or 0),
        "steps_avg": round(float(raw["steps_avg"]), 2) if raw["steps_avg"] is not None else None,
        "steps_total": int(raw["steps_total"] or 0),
    }


def compare_modes(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Сравнение single vs multi на одном классе Tasks из SQL-среза `class_mode`.

    Для каждого класса отдаёт пару агрегатов и дельту `multi − single` по числам панели.
    Отсутствующий режим — None, дельта без пары тоже None: ноль здесь был бы выдумкой
    (нет мульти-задач ≠ мульти-задачи работали так же). Дельты цены и токенов
    требуют полного покрытия, но известные части суммы остаются видны по режимам.
    """
    by_class: dict[str, dict[str, Mapping[str, Any]]] = {}
    for row in rows:
        by_class.setdefault(str(row["task_class"]), {})[str(row["mode"])] = row
    comparison: list[dict[str, Any]] = []
    for task_class in sorted(by_class):
        modes = by_class[task_class]
        single = modes.get("single")
        multi = modes.get("multi")
        entry: dict[str, Any] = {"task_class": task_class}
        for name, row in (("single", single), ("multi", multi)):
            entry[name] = (
                {field: row.get(field) for field in MODE_SUMMARY_FIELDS} if row is not None else None
            )
        entry["delta"] = {
            field: (
                round(float(multi.get(field)) - float(single.get(field)), 6)
                if single is not None and multi is not None
                and single.get(field) is not None and multi.get(field) is not None
                and not is_partial_metric(single, field) and not is_partial_metric(multi, field)
                else None
            )
            for field in COMPARISON_FIELDS
        }
        comparison.append(entry)
    return comparison


async def record_task_metrics(
    session: AsyncSession,
    task: Task,
    *,
    now: datetime,
    retries: int | None = None,
    run_started_at: datetime | None = None,
) -> bool:
    """Пишет метрики терминальной задачи (одна строка на задачу, повтор идемпотентен).

    False — строка уже была: первый терминальный исход не переписывается (ручной повтор задачи
    не превращает провал первой попытки в успех — pass@1 без выжившего bias). Вызывается в той же
    транзакции, что и терминальный переход: метрики не теряются при откате и не опережают исход.
    `retries`/`run_started_at` — переопределения для очередей, где повторы и старт живут не
    в `tasks.retry_count`/`agent_runs` (например, roy-очередь: `RoyJobSpec`).
    """
    if task.state not in {state.value for state in TERMINAL_TASK_STATES}:
        raise ValueError("task_metrics: задача не в терминальном состоянии")
    if now.tzinfo is None:
        raise ValueError("now: только aware datetime")
    retry_count = int(task.retry_count if retries is None else retries)
    if retry_count < 0:
        raise ValueError("retries: >= 0")
    steps = int(await session.scalar(
        select(func.count()).select_from(AgentEvent)
        .where(AgentEvent.task_id == task.id, AgentEvent.kind == "step")
    ) or 0)
    usage_rows = (await session.execute(
        select(
            UsageSettlement.tokens_in,
            UsageSettlement.tokens_out,
            UsageSettlement.effective_cost_usd,
            UsageEventRow.model,
            UsageEventRow.occurred_at,
        )
        .join(UsageEventRow, UsageSettlement.initial_event_id == UsageEventRow.event_id)
        .where(UsageEventRow.task_id == task.id, UsageEventRow.entry_kind == "attempt_final")
    )).all()
    children = int(await session.scalar(
        select(func.count()).select_from(Task).where(Task.parent_id == task.id)
    ) or 0)
    first_run_started_at = await session.scalar(
        select(func.min(AgentRun.issued_at)).where(AgentRun.task_id == task.id)
    )
    starts = [moment for moment in (run_started_at, first_run_started_at) if moment is not None]
    first_run_started_at = min(starts) if starts else None
    waits = (await session.execute(
        select(TaskWait.created_at, TaskWait.satisfied_at).where(TaskWait.task_id == task.id)
    )).all()
    artifact_bytes = int(await session.scalar(
        select(func.coalesce(func.sum(ArtifactRow.bytes), 0)).where(ArtifactRow.task_id == task.id)
    ) or 0)

    calls = len(usage_rows)
    if calls == 0:
        tokens_in: int | None = None
        tokens_out: int | None = None
        cost: Decimal | None = None
        cost_known = False
    else:
        tokens_in = (
            sum(int(row.tokens_in) for row in usage_rows)
            if all(row.tokens_in is not None for row in usage_rows) else None
        )
        tokens_out = (
            sum(int(row.tokens_out) for row in usage_rows)
            if all(row.tokens_out is not None for row in usage_rows) else None
        )
        cost_known = all(row.effective_cost_usd is not None for row in usage_rows)
        cost = (
            sum((row.effective_cost_usd for row in usage_rows), Decimal(0))
            if cost_known else None
        )
    dated_models = sorted(
        (row for row in usage_rows if row.model), key=lambda row: row.occurred_at, reverse=True
    )
    model = dated_models[0].model if dated_models else None

    wall = max(0.0, (now - task.created_at).total_seconds())
    coordination = coordination_seconds(
        created_at=task.created_at,
        finished_at=now,
        first_run_started_at=first_run_started_at,
        waits=[(row.created_at, row.satisfied_at) for row in waits],
    )
    stmt = pg_insert(TaskMetricsRow).values(
        task_id=task.id,
        task_class=task_class_of(task.params, task.role),
        role=task.role,
        model=model,
        mode=mode_of(children),
        state=task.state,
        outcome=task.result_outcome,
        first_attempt=task.retry_of is None and retry_count == 0,
        retries=retry_count,
        steps=steps,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        cost_usd=cost,
        cost_known=cost_known,
        usage_calls=calls,
        wall_clock_sec=wall,
        coordination_sec=coordination,
        artifact_bytes=artifact_bytes,
        children=children,
        recorded_at=now,
    ).on_conflict_do_nothing(index_elements=["task_id"])
    result = await session.execute(stmt)
    return result.rowcount == 1


def _solved_condition():
    return and_(
        TaskMetricsRow.state == "done",
        TaskMetricsRow.outcome.in_(tuple(METRIC_SUCCESS_OUTCOMES)),
    )


def _aggregate_columns() -> list[Any]:
    solved = _solved_condition()
    return [
        func.count().label("tasks"),
        func.count().filter(solved).label("solved"),
        func.count().filter(and_(solved, TaskMetricsRow.cost_known)).label("solved_cost_known"),
        func.count().filter(TaskMetricsRow.state == "failed").label("failed"),
        func.count().filter(TaskMetricsRow.state == "cancelled").label("cancelled"),
        func.count().filter(TaskMetricsRow.first_attempt).label("first_attempts"),
        func.count().filter(and_(TaskMetricsRow.first_attempt, solved)).label("solved_first"),
        func.count().filter(TaskMetricsRow.cost_known).label("cost_known_tasks"),
        func.sum(TaskMetricsRow.cost_usd).filter(TaskMetricsRow.cost_known).label("cost_total_usd"),
        func.sum(TaskMetricsRow.tokens_in).label("tokens_in_total"),
        func.sum(TaskMetricsRow.tokens_out).label("tokens_out_total"),
        func.count().filter(or_(
            TaskMetricsRow.tokens_in.is_(None), TaskMetricsRow.tokens_out.is_(None),
        )).label("tokens_unknown_tasks"),
        func.sum(TaskMetricsRow.usage_calls).label("usage_calls_total"),
        func.avg(TaskMetricsRow.wall_clock_sec).label("wall_clock_avg_sec"),
        func.sum(TaskMetricsRow.wall_clock_sec).label("wall_clock_total_sec"),
        func.avg(TaskMetricsRow.coordination_sec).label("coordination_avg_sec"),
        func.sum(TaskMetricsRow.coordination_sec).label("coordination_total_sec"),
        func.sum(TaskMetricsRow.artifact_bytes).label("artifact_bytes_total"),
        func.avg(TaskMetricsRow.steps).label("steps_avg"),
        func.sum(TaskMetricsRow.steps).label("steps_total"),
    ]


async def aggregate_task_metrics(
    session: AsyncSession,
    *,
    group_by: str = "class",
    since: datetime | None = None,
    task_class: str | None = None,
) -> list[dict[str, Any]]:
    """SQL-агрегат метрик по классу / модели / класс+режим / класс+модель. Пустая выборка — пустой список."""
    if group_by not in GROUPINGS:
        raise ValueError(f"group_by: один из {GROUPINGS}")
    if group_by == "class":
        keys = [TaskMetricsRow.task_class]
    elif group_by == "model":
        keys = [TaskMetricsRow.model]
    elif group_by == "class_model":
        keys = [TaskMetricsRow.task_class, TaskMetricsRow.model]
    else:
        keys = [TaskMetricsRow.task_class, TaskMetricsRow.mode]
    stmt = select(*keys, *_aggregate_columns()).group_by(*keys)
    conditions: list[Any] = []
    if since is not None:
        conditions.append(TaskMetricsRow.recorded_at >= since)
    if task_class is not None:
        conditions.append(TaskMetricsRow.task_class == task_class)
    if conditions:
        stmt = stmt.where(*conditions)
    if group_by == "model":
        stmt = stmt.order_by(func.count().desc(), TaskMetricsRow.model)
    else:
        stmt = stmt.order_by(*keys)
    rows = (await session.execute(stmt)).mappings().all()
    groups: list[dict[str, Any]] = []
    for row in rows:
        summary = summarize(row)
        if group_by in ("class", "class_mode", "class_model"):
            summary["task_class"] = row["task_class"]
        if group_by in ("model", "class_model"):
            summary["model"] = row["model"] or "—"
        if group_by == "class_mode":
            summary["mode"] = row["mode"]
        groups.append(summary)
    return groups


async def collect_task_metrics(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    days: int = DEFAULT_WINDOW_DAYS,
    task_class: str | None = None,
) -> dict[str, Any]:
    """Отчёт для панели: срез по классу/модели/классу+модели и сравнение single/multi в `mode_comparison`."""
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        raise ValueError("now: только aware datetime")
    if not 1 <= days <= MAX_WINDOW_DAYS:
        raise ValueError(f"days: 1..{MAX_WINDOW_DAYS}")
    since = moment - timedelta(days=days)
    by_class = await aggregate_task_metrics(session, group_by="class", since=since, task_class=task_class)
    by_model = await aggregate_task_metrics(session, group_by="model", since=since, task_class=task_class)
    by_class_mode = await aggregate_task_metrics(session, group_by="class_mode", since=since, task_class=task_class)
    by_class_model = await aggregate_task_metrics(session, group_by="class_model", since=since, task_class=task_class)
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": format_time(moment),
        "window_days": days,
        "task_class": task_class,
        "by_class": by_class,
        "by_model": by_model,
        "by_class_mode": by_class_mode,
        "by_class_model": by_class_model,
        "mode_comparison": compare_modes(by_class_mode),
    }
