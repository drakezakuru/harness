# SPDX-License-Identifier: AGPL-3.0-or-later
"""Карта роя: карточки узлов без гео — нагрузка, агенты, очередь, стоимость за 24 часа.

Источники (все опциональны, потому что волна 6 может быть собрана раньше волн 1–2):

* `roy_nodes` — зарегистрированные серверы (волна 1);
* `roy_node_metrics` — последний снимок RAM/CPU/диска (волна 1);
* `agent_registry` — живые агенты; `node_id` — uuid с FK на `roy_nodes` (волна 0/аудит);
* `roy_job_specs` + `tasks` — очередь по узлам (волна 1);
* `usage_settlements` + `usage_events` + `roy_job_specs` — стоимость задач узла (волна 5).

Никакая из этих таблиц не обязательна: чего нет — карточка честно показывает
`unknown`/`null`, а не выдуманный ноль. Формула ёмкости — из
`docs/планы/МАСТЕР-РОЙ/02-АРХИТЕКТУРА.md` §4.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.wire.types import format_time

METRICS_STALE_SECONDS = 180
COST_WINDOW = timedelta(hours=24)
DISK_LOW_GB = 20.0
RAM_PER_SLOT_MB = 200.0


async def _has_table(session: AsyncSession, name: str) -> bool:
    try:
        return bool(await session.scalar(text("SELECT to_regclass(:name)"), {"name": f"public.{name}"}))
    except Exception:  # noqa: BLE001 — карта не должна ронять панель из-за отсутствия волны
        return False


async def _has_column(session: AsyncSession, table: str, column: str) -> bool:
    try:
        return bool(
            await session.scalar(
                text("""
SELECT 1 FROM information_schema.columns
WHERE table_schema = 'public' AND table_name = :table AND column_name = :column
"""),
                {"table": table, "column": column},
            )
        )
    except Exception:  # noqa: BLE001
        return False


def capacity(
    *,
    max_agents: int | None,
    agents_running: int,
    free_ram_mb: int | None,
    load1: float | None,
    disk_free_gb: float | None,
) -> float:
    """Ёмкость узла по формуле архитектуры; неизвестные метрики не дают ложного плюса."""
    slots = max(0, int(max_agents or 0) - int(agents_running or 0))
    parts = [slots * 10.0]
    if free_ram_mb is not None:
        parts.append(min(max(0.0, float(free_ram_mb)) / RAM_PER_SLOT_MB, 20.0))
    if load1 is not None:
        parts.append(-max(0.0, float(load1)) * 5.0)
    if disk_free_gb is not None and float(disk_free_gb) < DISK_LOW_GB:
        parts.append(-50.0)
    return round(sum(parts), 3)


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def build_card(
    node: Mapping[str, Any],
    *,
    metrics: Mapping[str, Any] | None,
    agents_running: int = 0,
    agents_failed: int = 0,
    queue_count: int = 0,
    cost_24h: float | None = None,
    now: datetime,
) -> dict[str, Any]:
    max_agents = _as_int(node.get("max_agents"))
    if max_agents is None and metrics is not None:
        max_agents = _as_int(metrics.get("agents_max"))
    running = max(0, int(agents_running or 0))
    if not running and metrics is not None:
        running = max(0, _as_int(metrics.get("agents_running")) or 0)
    load1 = _as_float(metrics.get("load1")) if metrics else None
    load5 = _as_float(metrics.get("load5")) if metrics else None
    free_ram = _as_int(metrics.get("ram_free_mb")) if metrics else None
    total_ram = _as_int(metrics.get("ram_total_mb")) if metrics else None
    disk_free = _as_float(metrics.get("disk_free_gb")) if metrics else None
    measured_at = metrics.get("at") if metrics else None
    age = None
    if isinstance(measured_at, datetime):
        age = max(0, int((now - measured_at.astimezone(UTC)).total_seconds()))

    reasons: list[str] = []
    if not bool(node.get("enabled", True)):
        health = "off"
        reasons.append("выключен владельцем")
    elif metrics is None:
        health = "unknown"
        reasons.append("нет метрик")
    elif age is not None and age > METRICS_STALE_SECONDS:
        health = "stale"
        reasons.append("метрики устарели")
    elif disk_free is not None and disk_free < DISK_LOW_GB:
        health = "degraded"
        reasons.append("мало свободного места")
    elif max_agents is not None and running >= max_agents:
        health = "busy"
        reasons.append("нет свободных слотов")
    else:
        health = "ok"

    score = (
        capacity(
            max_agents=max_agents,
            agents_running=running,
            free_ram_mb=free_ram,
            load1=load1,
            disk_free_gb=disk_free,
        )
        if health not in ("off", "unknown", "stale")
        else 0.0
    )
    if health in ("off", "unknown", "stale") and not reasons:
        reasons.append("не берёт задачи")

    return {
        "node_id": str(node.get("node_id")) if node.get("node_id") is not None else None,
        "name": node.get("name"),
        "host": node.get("host"),
        "roles": list(node.get("roles") or []),
        "enabled": bool(node.get("enabled", True)),
        "health": health,
        "reasons": reasons,
        "load1": load1,
        "load5": load5,
        "ram_free_mb": free_ram,
        "ram_total_mb": total_ram,
        "disk_free_gb": disk_free,
        "agents_running": running,
        "agents_failed": max(0, int(agents_failed or 0)),
        "agents_max": max_agents,
        "queue_count": max(0, int(queue_count or 0)),
        "cost_24h_usd": None if cost_24h is None else round(float(cost_24h), 6),
        "capacity": score,
        "metrics_at": format_time(measured_at) if isinstance(measured_at, datetime) else None,
        "metrics_age_seconds": age,
    }


def build_cards(
    nodes: Iterable[Mapping[str, Any]],
    *,
    metrics: Mapping[str, Mapping[str, Any]] | None = None,
    agents: Mapping[str, Mapping[str, Any]] | None = None,
    queue: Mapping[str, int] | None = None,
    cost: Mapping[str, float] | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Чистая сборка карточек: удобно тестировать без БД."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    metrics = metrics or {}
    agents = agents or {}
    queue = queue or {}
    cost = cost or {}
    cards = []
    for node in nodes:
        key = str(node.get("node_id")) if node.get("node_id") is not None else str(node.get("name"))
        agent_info = agents.get(key, {})
        cards.append(
            build_card(
                node,
                metrics=metrics.get(key),
                agents_running=_as_int(agent_info.get("running")) or 0,
                agents_failed=_as_int(agent_info.get("failed")) or 0,
                queue_count=queue.get(key, 0),
                cost_24h=cost.get(key),
                now=current,
            )
        )
    return cards


async def _nodes(session: AsyncSession) -> list[dict[str, Any]]:
    if not await _has_table(session, "roy_nodes"):
        return []
    rows = (
        await session.execute(
            text("""
SELECT node_id, name, host, api_base, roles, max_agents, enabled, created_at, updated_at
FROM roy_nodes ORDER BY name
""")
        )
    ).mappings().all()
    return [dict(row) for row in rows]


async def _metrics(session: AsyncSession) -> dict[str, dict[str, Any]]:
    if not await _has_table(session, "roy_node_metrics"):
        return {}
    rows = (
        await session.execute(
            text("""
SELECT DISTINCT ON (node_id) node_id, at, load1, load5, ram_free_mb, ram_total_mb,
       disk_free_gb, agents_running, agents_max
FROM roy_node_metrics
ORDER BY node_id, at DESC
""")
        )
    ).mappings().all()
    return {str(row["node_id"]): dict(row) for row in rows}


async def _agents(session: AsyncSession) -> dict[str, dict[str, Any]]:
    if not await _has_table(session, "agent_registry"):
        return {}
    if not await _has_column(session, "agent_registry", "node_id"):
        return {}
    if not await _has_table(session, "roy_nodes"):
        return {}
    rows = (
        await session.execute(
            text("""
SELECT a.node_id,
       count(*) FILTER (WHERE a.status IN ('queued', 'running', 'stopping')) AS running,
       count(*) FILTER (WHERE a.status = 'failed') AS failed
FROM agent_registry a
JOIN roy_nodes n ON n.node_id = a.node_id
WHERE a.registered_at >= now() - interval '7 days'
GROUP BY a.node_id
""")
        )
    ).mappings().all()
    return {str(row["node_id"]): {"running": int(row["running"] or 0), "failed": int(row["failed"] or 0)} for row in rows}


async def _queue(session: AsyncSession) -> dict[str, int]:
    if not (await _has_table(session, "tasks") and await _has_table(session, "roy_job_specs")):
        return {}
    rows = (
        await session.execute(
            text("""
SELECT s.node_pin AS node_id, count(*) AS queued
FROM tasks t JOIN roy_job_specs s ON s.task_id = t.id
WHERE t.state = 'queued' AND s.node_pin IS NOT NULL
GROUP BY s.node_pin
""")
        )
    ).mappings().all()
    return {str(row["node_id"]): int(row["queued"] or 0) for row in rows}


async def _cost(session: AsyncSession, now: datetime) -> dict[str, float]:
    if not (
        await _has_table(session, "usage_settlements")
        and await _has_table(session, "usage_events")
        and await _has_table(session, "roy_job_specs")
    ):
        return {}
    rows = (
        await session.execute(
            text("""
SELECT s.node_pin AS node_id, COALESCE(sum(us.effective_cost_usd), 0) AS cost
FROM usage_settlements us
JOIN usage_events e ON e.attempt_id = us.attempt_id AND e.entry_kind = 'attempt_final'
JOIN roy_job_specs s ON s.task_id = e.task_id
WHERE us.occurred_at >= :since AND s.node_pin IS NOT NULL
GROUP BY s.node_pin
"""),
            {"since": now - COST_WINDOW},
        )
    ).mappings().all()
    return {str(row["node_id"]): float(row["cost"] or 0) for row in rows}


async def node_cards(session: AsyncSession, *, now: datetime | None = None) -> list[dict[str, Any]]:
    current = (now or datetime.now(UTC)).astimezone(UTC)
    return build_cards(
        await _nodes(session),
        metrics=await _metrics(session),
        agents=await _agents(session),
        queue=await _queue(session),
        cost=await _cost(session, current),
        now=current,
    )