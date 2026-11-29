"""KPI роя (success rate, lead time, cost per task, autonomy) и внешние метрики.

Чистые функции считают KPI по уже собранным фактам задач — их проверяют unit-тесты без БД.
`collect_kpi` читает `tasks`, `task_waits` и `usage_events`/`usage_settlements` за окно (30 дней);
`collect_scrape` отдаёт дешёвый снимок для Prometheus (`/metrics`). Где данных нет — честный
`status="no_data"` с причиной, а не выдуманный ноль.

Точка подключения: файл `api/routes/kpi.py` сам попадает в приложение через `discover_routers`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.agent_registry import AgentRegistryEntry
from swarmdeck.core.models.core import Task, TaskWait
from swarmdeck.core.models.roy_control import RoyNode
from swarmdeck.core.models.usage import UsageEventRow, UsageSettlement
from swarmdeck.wire.enums import TaskState, WaitReason
from swarmdeck.wire.types import format_time

SCHEMA_VERSION = "0.1"
DEFAULT_WINDOW_DAYS = 30
MAX_TASK_ROWS = 100_000
MAX_SCRAPE_ROWS = 10_000
COST_WINDOW = timedelta(hours=24)
FAILURE_WINDOW = timedelta(hours=24)

M_SUCCESS_RATE = "success_rate"
M_LEAD_TIME = "lead_time"
M_COST_PER_TASK = "cost_per_task"
M_AUTONOMY_SHARE = "autonomy_share"

TERMINAL_STATES = frozenset({TaskState.done.value, TaskState.failed.value, TaskState.cancelled.value})
DECIDED_STATES = frozenset({TaskState.done.value, TaskState.failed.value})
SUCCESS_OUTCOMES = frozenset({"completed", "partial"})

SCRAPE_QUEUE_DEPTH = "swarmdeck_queue_depth"
SCRAPE_ACTIVE_AGENTS = "swarmdeck_active_agents"
SCRAPE_FAILURES = "swarmdeck_failures_24h"
SCRAPE_COST = "swarmdeck_cost_usd_24h"
SCRAPE_HEARTBEAT = "swarmdeck_heartbeat_age_seconds"
SCRAPE_NODE_HEARTBEAT = "swarmdeck_node_heartbeat_age_seconds"


@dataclass(frozen=True)
class TaskFact:
    """Одна завершённая задача в окне KPI."""

    task_id: str
    state: str
    outcome: str | None
    created_at: datetime
    finished_at: datetime
    cost_usd: float = 0.0
    cost_known: bool = False
    owner_waited: bool = False


@dataclass(frozen=True)
class KpiValue:
    """Значение KPI или честное «нет данных» с причиной."""

    name: str
    status: str
    value: float | None
    unit: str
    sample_size: int
    source: str
    reason: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "value": self.value,
            "unit": self.unit,
            "sample_size": self.sample_size,
            "source": self.source,
            "reason": self.reason,
            "details": self.details,
        }


def _no_data(name: str, unit: str, source: str, reason: str, **details: Any) -> KpiValue:
    return KpiValue(
        name=name,
        status="no_data",
        value=None,
        unit=unit,
        sample_size=0,
        source=source,
        reason=reason,
        details=details,
    )


def _is_success(task: TaskFact) -> bool:
    return task.state == TaskState.done.value and (task.outcome is None or task.outcome in SUCCESS_OUTCOMES)


def _is_failure(task: TaskFact) -> bool:
    return task.state == TaskState.failed.value


def _terminal(tasks: Iterable[TaskFact]) -> list[TaskFact]:
    return [task for task in tasks if task.state in TERMINAL_STATES]


def _decided(tasks: Iterable[TaskFact]) -> list[TaskFact]:
    return [task for task in tasks if task.state in DECIDED_STATES]


def _percentile(sorted_values: Sequence[float], share: float) -> float:
    if not sorted_values:
        return 0.0
    index = min(len(sorted_values) - 1, max(0, round((len(sorted_values) - 1) * share)))
    return sorted_values[index]


def success_rate(tasks: Iterable[TaskFact]) -> KpiValue:
    """Доля успешных среди решённых: done / (done + failed); отменённые владельцем не входят."""
    facts = list(tasks)
    decided = _decided(facts)
    by_state: dict[str, int] = {}
    for task in _terminal(facts):
        by_state[task.state] = by_state.get(task.state, 0) + 1
    successes = sum(1 for task in decided if _is_success(task))
    failures = sum(1 for task in decided if _is_failure(task))
    if successes + failures == 0:
        return _no_data(
            M_SUCCESS_RATE,
            "ratio",
            "db:tasks",
            "завершённых успехом или провалом задач в окне нет",
            by_state=by_state,
        )
    return KpiValue(
        name=M_SUCCESS_RATE,
        status="ok",
        value=round(successes / (successes + failures), 4),
        unit="ratio",
        sample_size=successes + failures,
        source="db:tasks",
        details={"successes": successes, "failures": failures, "by_state": by_state},
    )


def lead_time(tasks: Iterable[TaskFact]) -> KpiValue:
    """Среднее время от создания до завершения (done/failed), секунды; p50/p95 — в details."""
    durations: list[float] = []
    for task in _decided(tasks):
        seconds = (task.finished_at - task.created_at).total_seconds()
        if seconds >= 0:
            durations.append(seconds)
    if not durations:
        return _no_data(
            M_LEAD_TIME,
            "s",
            "db:tasks",
            "нет задач с корректным временем старта и финиша",
        )
    ordered = sorted(durations)
    return KpiValue(
        name=M_LEAD_TIME,
        status="ok",
        value=round(sum(durations) / len(durations), 3),
        unit="s",
        sample_size=len(durations),
        source="db:tasks",
        details={
            "p50": round(_percentile(ordered, 0.5), 3),
            "p95": round(_percentile(ordered, 0.95), 3),
            "min": round(ordered[0], 3),
            "max": round(ordered[-1], 3),
        },
    )


def cost_per_task(
    tasks: Iterable[TaskFact], costs: Mapping[str, float] | None = None
) -> KpiValue:
    """Стоимость одной успешной задачи: сумма известных затрат окна / число done.

    Задачи без записи расхода не растворяются молча: их число — в `details.tasks_without_cost`.
    """
    terminal = _terminal(tasks)
    successes = [task for task in terminal if _is_success(task)]
    if not successes:
        return _no_data(
            M_COST_PER_TASK,
            "usd",
            "db:usage_settlements+usage_events",
            "успешных задач в окне нет — делить не на что",
        )
    mapping = {str(key): float(value) for key, value in (costs or {}).items()}
    total = 0.0
    known = 0
    missing = 0
    for task in terminal:
        if task.cost_known:
            total += float(task.cost_usd)
            known += 1
        elif task.task_id in mapping:
            total += float(mapping[task.task_id])
            known += 1
        else:
            missing += 1
    return KpiValue(
        name=M_COST_PER_TASK,
        status="ok",
        value=round(total / len(successes), 6),
        unit="usd",
        sample_size=len(successes),
        source="db:usage_settlements+usage_events",
        details={
            "total_cost_usd": round(total, 6),
            "successful_tasks": len(successes),
            "tasks_with_cost": known,
            "tasks_without_cost": missing,
        },
    )


def autonomy_share(tasks: Iterable[TaskFact]) -> KpiValue:
    """Доля решённых задач без вопроса владельцу (task_waits reason=owner)."""
    terminal = _decided(tasks)
    if not terminal:
        return _no_data(
            M_AUTONOMY_SHARE,
            "ratio",
            "db:tasks+task_waits",
            "решённых задач в окне нет",
        )
    intervened = sum(1 for task in terminal if task.owner_waited)
    return KpiValue(
        name=M_AUTONOMY_SHARE,
        status="ok",
        value=round((len(terminal) - intervened) / len(terminal), 4),
        unit="ratio",
        sample_size=len(terminal),
        source="db:tasks+task_waits",
        details={
            "terminal_tasks": len(terminal),
            "without_intervention": len(terminal) - intervened,
            "with_owner_question": intervened,
        },
    )


def compute_kpis(tasks: Iterable[TaskFact]) -> dict[str, KpiValue]:
    facts = list(tasks)
    return {
        M_SUCCESS_RATE: success_rate(facts),
        M_LEAD_TIME: lead_time(facts),
        M_COST_PER_TASK: cost_per_task(facts),
        M_AUTONOMY_SHARE: autonomy_share(facts),
    }


def build_history(
    tasks: Iterable[TaskFact], *, now: datetime, days: int = DEFAULT_WINDOW_DAYS
) -> list[dict[str, Any]]:
    """История KPI по календарным дням UTC: ровно `days` записей, пустой день — no_data."""
    if now.tzinfo is None:
        raise ValueError("now: только aware datetime")
    if days < 1 or days > 366:
        raise ValueError("days: 1..366")
    buckets: dict[date, list[TaskFact]] = {}
    today = now.astimezone(UTC).date()
    first = today - timedelta(days=days - 1)
    for fact in tasks:
        day = fact.finished_at.astimezone(UTC).date()
        if first <= day <= today:
            buckets.setdefault(day, []).append(fact)
    history: list[dict[str, Any]] = []
    for offset in range(days - 1, -1, -1):
        day = today - timedelta(days=offset)
        facts = buckets.get(day, [])
        kpis = compute_kpis(facts)
        history.append(
            {
                "date": day.isoformat(),
                "tasks": len(facts),
                "kpis": {name: value.to_dict() for name, value in kpis.items()},
            }
        )
    return history


@dataclass(frozen=True)
class ScrapeSnapshot:
    """Дешёвый снимок для Prometheus; все значения — агрегаты, без имён и секретов."""

    queue_depth: int
    active_agents: int
    failures_24h: int
    cost_usd_24h: float
    heartbeat_age_seconds: float
    node_heartbeat_age_seconds: dict[str, float] = field(default_factory=dict)


def render_prometheus(snapshot: ScrapeSnapshot) -> str:
    """Текст в формате Prometheus 0.0.4; -1 у heartbeat = активных агентов нет."""
    lines: list[str] = []

    def simple(name: str, help_text: str, value: str) -> None:
        lines.extend((f"# HELP {name} {help_text}", f"# TYPE {name} gauge", f"{name} {value}"))

    simple(SCRAPE_QUEUE_DEPTH, "Задач в очереди (state=queued).", _number(snapshot.queue_depth))
    simple(SCRAPE_ACTIVE_AGENTS, "Агентов в работе (agent_registry.status=running).",
           _number(snapshot.active_agents))
    simple(SCRAPE_FAILURES, "Задач, завершившихся провалом за последние 24 часа.",
           _number(snapshot.failures_24h))
    simple(SCRAPE_COST, "Известный расход в USD за последние 24 часа.", _number(snapshot.cost_usd_24h))
    simple(
        SCRAPE_HEARTBEAT,
        "Возраст последнего пульса среди активных агентов, секунды; -1 — активных нет.",
        _number(snapshot.heartbeat_age_seconds),
    )

    lines.extend((
        f"# HELP {SCRAPE_NODE_HEARTBEAT} Возраст последнего heartbeat узла роя, секунды.",
        f"# TYPE {SCRAPE_NODE_HEARTBEAT} gauge",
    ))
    for name, age in sorted(snapshot.node_heartbeat_age_seconds.items()):
        lines.append(f'{SCRAPE_NODE_HEARTBEAT}{{node="{_escape(name)}"}} {_number(age)}')
    return "\n".join(lines) + "\n"


def _number(value: float | int) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if value == int(value):
        return str(int(value))
    return f"{value:.6f}".rstrip("0").rstrip(".")


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


async def _fetch_task_facts(session: AsyncSession, since: datetime) -> tuple[list[TaskFact], bool]:
    rows = (
        await session.execute(
            select(Task.id, Task.state, Task.result_outcome, Task.created_at, Task.updated_at)
            .where(Task.state.in_(tuple(TERMINAL_STATES)), Task.updated_at >= since)
            .order_by(Task.updated_at.desc())
            .limit(MAX_TASK_ROWS + 1)
        )
    ).all()
    truncated = len(rows) > MAX_TASK_ROWS
    selected = rows[:MAX_TASK_ROWS]
    ids = [row.id for row in selected]

    waited: set[Any] = set()
    costs: dict[Any, float] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        waited.update(
            (await session.execute(
                select(TaskWait.task_id)
                .where(
                    TaskWait.task_id.in_(chunk),
                    TaskWait.reason == WaitReason.owner.value,
                    TaskWait.question_id.is_not(None),
                )
                .distinct()
            )).scalars().all()
        )
        cost_rows = (
            await session.execute(
                select(UsageEventRow.task_id, func.sum(UsageSettlement.effective_cost_usd))
                .join(UsageSettlement, UsageSettlement.initial_event_id == UsageEventRow.event_id)
                .where(
                    UsageEventRow.task_id.in_(chunk),
                    UsageSettlement.effective_cost_usd.is_not(None),
                )
                .group_by(UsageEventRow.task_id)
            )
        ).all()
        for task_id, amount in cost_rows:
            costs[task_id] = float(amount or 0)

    facts = [
        TaskFact(
            task_id=str(row.id),
            state=row.state,
            outcome=row.result_outcome,
            created_at=row.created_at,
            finished_at=row.updated_at or row.created_at,
            cost_usd=costs.get(row.id, 0.0),
            cost_known=row.id in costs,
            owner_waited=row.id in waited,
        )
        for row in selected
    ]
    return facts, truncated


async def collect_kpi(
    session: AsyncSession, *, now: datetime | None = None, days: int = DEFAULT_WINDOW_DAYS
) -> dict[str, Any]:
    """Отчёт KPI и история за `days` дней (по умолчанию 30) для панели."""
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        raise ValueError("now: только aware datetime")
    since = moment - timedelta(days=days)
    facts, truncated = await _fetch_task_facts(session, since)
    kpis = compute_kpis(facts)
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": format_time(moment),
        "window_days": days,
        "kpis": {name: value.to_dict() for name, value in kpis.items()},
        "history": build_history(facts, now=moment, days=days),
        "truncated": truncated,
    }
    if truncated:
        report["reason"] = f"выборка обрезана до {MAX_TASK_ROWS} задач"
    return report


async def collect_scrape(session: AsyncSession, *, now: datetime | None = None) -> ScrapeSnapshot:
    """Снимок пяти метрик для внешнего мониторинга."""
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        raise ValueError("now: только aware datetime")
    queue_depth = int(await session.scalar(
        select(func.count()).select_from(Task).where(Task.state == TaskState.queued.value)
    ) or 0)
    active_agents = int(await session.scalar(
        select(func.count()).select_from(AgentRegistryEntry)
        .where(AgentRegistryEntry.status == "running")
    ) or 0)
    failures = int(await session.scalar(
        select(func.count()).select_from(Task)
        .where(Task.state == TaskState.failed.value, Task.updated_at >= moment - FAILURE_WINDOW)
    ) or 0)
    cost = await session.scalar(
        select(func.coalesce(func.sum(UsageSettlement.effective_cost_usd), 0))
        .where(
            UsageSettlement.effective_cost_usd.is_not(None),
            UsageSettlement.occurred_at >= moment - COST_WINDOW,
        )
    )
    last_beat = await session.scalar(
        select(func.max(AgentRegistryEntry.heartbeat_at))
        .where(AgentRegistryEntry.status == "running")
    )
    age = -1.0 if last_beat is None else max(0.0, (moment - last_beat).total_seconds())

    node_rows = (
        await session.execute(
            select(RoyNode.name, RoyNode.last_seen_at)
            .where(RoyNode.enabled.is_(True), RoyNode.last_seen_at.is_not(None))
            .order_by(RoyNode.name)
            .limit(MAX_SCRAPE_ROWS)
        )
    ).all()
    node_ages = {
        str(name): max(0.0, (moment - seen).total_seconds())
        for name, seen in node_rows
        if seen is not None
    }
    return ScrapeSnapshot(
        queue_depth=queue_depth,
        active_agents=active_agents,
        failures_24h=failures,
        cost_usd_24h=float(Decimal(cost or 0)),
        heartbeat_age_seconds=round(age, 3),
        node_heartbeat_age_seconds={name: round(value, 3) for name, value in node_ages.items()},
    )