# SPDX-License-Identifier: AGPL-3.0-or-later
"""Стоимость роя: агрегаты `roy_usage_ledger` по задаче/агенту и отчёт «оценка плана vs факт».

Источник фактов — append-only журнал `roy_usage_ledger` (волна 5): в нём уже есть
`job_id`, `agent`, `model`, `tokens_in/out`, `cost_usd` и признак неизвестной цены
(`cost_usd IS NULL`). Ноль при неизвестной цене не подставляется: такие вызовы считаются
отдельно в `unknown_calls` (B29).

Оценка хранится в `swarm_plans.estimated_cost_usd`; `conductor.launch_plan` обновляет её
при запуске, поэтому отчёт всегда сравнивает с оценкой, зафиксированной на старте.
Плана нет/оценки нет — `estimate_usd = null`, отклонение не выдумывается.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.services import roy_economy

_COST_SCALE = Decimal("0.000000000001")
_JOB_LIMIT = 500
_PLAN_LIMIT = 50


async def _has_table(session: AsyncSession, name: str) -> bool:
    try:
        return bool(await session.scalar(text("SELECT to_regclass(:name)"), {"name": f"public.{name}"}))
    except Exception:  # noqa: BLE001 — экран стоимости не должен ронять панель из-за отсутствия волны
        return False


def _money(value: Any) -> Decimal:
    if value is None:
        return Decimal(0)
    try:
        amount = Decimal(str(value)).quantize(_COST_SCALE).normalize()
        return Decimal(format(amount, "f"))
    except (ArithmeticError, ValueError):
        return Decimal(0)


def _model_entry(model: Any) -> dict[str, Any]:
    return {
        "model": str(model) if model is not None else None,
        "calls": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "cost_usd": "0",
        "unknown_calls": 0,
    }


def _empty() -> dict[str, Any]:
    return {
        "calls": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "cost_usd": "0",
        "unknown_calls": 0,
        "by_model": [],
    }


def _add_model(target: dict[str, Any], row: Mapping[str, Any]) -> None:
    model = row["model"]
    key = str(model) if model is not None else None
    entry = next((item for item in target["by_model"] if item["model"] == key), None)
    if entry is None:
        entry = _model_entry(model)
        target["by_model"].append(entry)
    entry["calls"] += int(row["calls"] or 0)
    entry["tokens_in"] += int(row["tokens_in"] or 0)
    entry["tokens_out"] += int(row["tokens_out"] or 0)
    entry["cost_usd"] = str(_money(entry["cost_usd"]) + _money(row["known_cost_usd"]))
    entry["unknown_calls"] += int(row["unknown_calls"] or 0)


def _add_row(target: dict[str, Any], row: Mapping[str, Any]) -> None:
    target["calls"] += int(row["calls"] or 0)
    target["tokens_in"] += int(row["tokens_in"] or 0)
    target["tokens_out"] += int(row["tokens_out"] or 0)
    target["cost_usd"] = str(_money(target["cost_usd"]) + _money(row["known_cost_usd"]))
    target["unknown_calls"] += int(row["unknown_calls"] or 0)
    _add_model(target, row)


def _finish(target: dict[str, Any]) -> dict[str, Any]:
    target["tokens_total"] = target["tokens_in"] + target["tokens_out"]
    target["by_model"].sort(key=lambda item: (item["tokens_in"] + item["tokens_out"], item["calls"]), reverse=True)
    return target


def _owner_clause(alias: str = "l") -> str:
    return f"({alias}.owner_id = :owner OR {alias}.owner_id IS NULL)"


async def job_costs(session: AsyncSession, owner_id: uuid.UUID) -> list[dict[str, Any]]:
    """Стоимость по задачам владельца: все свежие задачи, даже без вызовов (нули честные)."""
    if not (await _has_table(session, "tasks") and await _has_table(session, "roy_usage_ledger")):
        return []
    tasks = (
        await session.execute(
            text(
                "SELECT id AS job_id FROM tasks WHERE created_by = :owner "
                "ORDER BY created_at DESC LIMIT :limit"
            ),
            {"owner": owner_id, "limit": _JOB_LIMIT},
        )
    ).mappings().all()
    if not tasks:
        return []
    ids = [row["job_id"] for row in tasks]
    result: dict[str, dict[str, Any]] = {str(job_id): _empty() for job_id in ids}
    rows = (
        await session.execute(
            text(
                "SELECT l.job_id, l.model, count(*) AS calls, "
                "coalesce(sum(l.tokens_in), 0) AS tokens_in, coalesce(sum(l.tokens_out), 0) AS tokens_out, "
                "coalesce(sum(l.cost_usd), 0) AS known_cost_usd, "
                "count(*) FILTER (WHERE l.cost_usd IS NULL) AS unknown_calls "
                "FROM roy_usage_ledger l WHERE l.job_id = ANY(:ids) AND " + _owner_clause("l") + " "
                "GROUP BY l.job_id, l.model"
            ),
            {"ids": ids, "owner": owner_id},
        )
    ).mappings().all()
    for row in rows:
        key = str(row["job_id"])
        if key not in result:
            continue
        _add_row(result[key], row)
    return [{"job_id": key, **_finish(value)} for key, value in result.items()]


async def agent_costs(session: AsyncSession, owner_id: uuid.UUID) -> list[dict[str, Any]]:
    """Стоимость по агентам: группировка журнала по имени агента и модели."""
    if not await _has_table(session, "roy_usage_ledger"):
        return []
    rows = (
        await session.execute(
            text(
                "SELECT coalesce(l.agent, '—') AS agent, l.model, count(*) AS calls, "
                "coalesce(sum(l.tokens_in), 0) AS tokens_in, coalesce(sum(l.tokens_out), 0) AS tokens_out, "
                "coalesce(sum(l.cost_usd), 0) AS known_cost_usd, "
                "count(*) FILTER (WHERE l.cost_usd IS NULL) AS unknown_calls "
                "FROM roy_usage_ledger l WHERE " + _owner_clause("l") + " "
                "GROUP BY l.agent, l.model ORDER BY l.agent"
            ),
            {"owner": owner_id},
        )
    ).mappings().all()
    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = str(row["agent"])
        target = result.setdefault(key, _empty())
        _add_row(target, row)
    items = [{"agent": key, **_finish(value)} for key, value in result.items()]
    items.sort(key=lambda item: (item["tokens_total"], item["calls"]), reverse=True)
    return items


def _plan_actual(tasks: Iterable[Mapping[str, Any]], ledger: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Сумма факта по задачам одного плана из строк журнала (job_id, model)."""
    plan_tasks = {str(row["id"]) for row in tasks}
    target = _empty()
    for row in ledger:
        if str(row["job_id"]) not in plan_tasks:
            continue
        _add_row(target, row)
    return _finish(target)


async def wave_reports(session: AsyncSession, owner_id: uuid.UUID) -> list[dict[str, Any]]:
    """Отчёт волны: оценка плана (`swarm_plans`) против факта (`roy_usage_ledger`).

    В текущей системе единица волны — запущенный план (`swarm_plans`), а задачи плана
    связаны через `tasks.params.swarm_plan_id`; дочерние задачи (`tasks.parent_id`)
    учитываются рекурсивно, иначе расход детей выпадал бы из факта. Оценка сохраняется при запуске
    (`conductor.launch_plan`). В отчёт попадают только `status = 'launched'`:
    у предложенного/сухого плана факта ещё нет, и отклонение «−100 %» было бы ложью.
    Если оценки нет — `deviation_usd/pct = null`.
    """
    if not (await _has_table(session, "swarm_plans") and await _has_table(session, "tasks")):
        return []
    plans = (
        await session.execute(
            text(
                "SELECT p.id AS plan_id, coalesce(p.plan->>'title', '') AS title, p.status, "
                "p.estimated_cost_usd, p.estimated_agents, p.created_at "
                "FROM swarm_plans p WHERE p.created_by = :owner AND p.status = 'launched' "
                "ORDER BY p.created_at DESC LIMIT :limit"
            ),
            {"owner": owner_id, "limit": _PLAN_LIMIT},
        )
    ).mappings().all()
    if not plans:
        return []
    plan_ids = [str(row["plan_id"]) for row in plans]
    # Дочерние задачи (parent_id), созданные агентом плана, тоже относятся к волне:
    # у них нет своего params.swarm_plan_id, но расход принадлежит этому плану.
    task_rows = (
        await session.execute(
            text(
                "WITH RECURSIVE plan_tasks(id, plan_id) AS ("
                "  SELECT t.id, t.params->>'swarm_plan_id' FROM tasks t "
                "  WHERE t.params->>'swarm_plan_id' = ANY(:plan_ids) AND t.created_by = :owner "
                "  UNION "
                "  SELECT c.id, pt.plan_id FROM tasks c JOIN plan_tasks pt ON c.parent_id = pt.id"
                ") SELECT id, plan_id FROM plan_tasks"
            ),
            {"plan_ids": plan_ids, "owner": owner_id},
        )
    ).mappings().all()
    ledger: list[Mapping[str, Any]] = []
    has_ledger = await _has_table(session, "roy_usage_ledger")
    if has_ledger and task_rows:
        ledger = (
            await session.execute(
                text(
                    "SELECT l.job_id, l.model, count(*) AS calls, "
                    "coalesce(sum(l.tokens_in), 0) AS tokens_in, coalesce(sum(l.tokens_out), 0) AS tokens_out, "
                    "coalesce(sum(l.cost_usd), 0) AS known_cost_usd, "
                    "count(*) FILTER (WHERE l.cost_usd IS NULL) AS unknown_calls "
                    "FROM roy_usage_ledger l WHERE l.job_id = ANY(:job_ids) AND " + _owner_clause("l") + " "
                    "GROUP BY l.job_id, l.model"
                ),
                {"job_ids": [row["id"] for row in task_rows], "owner": owner_id},
            )
        ).mappings().all()
    by_plan: dict[str, list[Mapping[str, Any]]] = {}
    for row in task_rows:
        by_plan.setdefault(str(row["plan_id"]), []).append(row)
    items: list[dict[str, Any]] = []
    for plan in plans:
        plan_key = str(plan["plan_id"])
        actual = _plan_actual(by_plan.get(plan_key, []), ledger)
        estimate = plan["estimated_cost_usd"]
        estimate_usd = None if estimate is None else str(_money(estimate))
        deviation_usd = None
        deviation_pct = None
        if estimate_usd is not None:
            diff = _money(actual["cost_usd"]) - _money(estimate_usd)
            deviation_usd = str(diff)
            if _money(estimate_usd) > 0:
                deviation_pct = round(float(diff / _money(estimate_usd) * 100), 2)
        items.append(
            {
                "plan_id": plan_key,
                "title": str(plan["title"] or ""),
                "status": str(plan["status"]),
                "task_count": len(by_plan.get(plan_key, [])),
                "estimated_agents": int(plan["estimated_agents"] or 0),
                "estimate_usd": estimate_usd,
                "actual_usd": actual["cost_usd"],
                "deviation_usd": deviation_usd,
                "deviation_pct": deviation_pct,
                **{key: value for key, value in actual.items() if key != "cost_usd"},
            }
        )
    return items

async def tool_costs(session: AsyncSession, owner_id: uuid.UUID, *, days: int = 30) -> list[dict[str, Any]]:
    """Расход на платные инструменты (Parallel, TinyFish, X) из `usage_settlements`.

    Зачем отдельно: расход моделей лежит в `roy_usage_ledger`, а платные вызовы
    инструментов — в `usage_settlements` с `service = 'tool:<имя>'`. Владелец должен
    видеть обе цифры рядом, иначе «Parallel дёшево» остаётся догадкой.
    """
    _ = owner_id  # у usage_settlements нет владельца: счёт общий на инсталляцию
    if not await _has_table(session, "usage_settlements"):
        return []
    rows = (
        await session.execute(
            text(
                "SELECT service, count(*) AS calls, coalesce(sum(effective_cost_usd), 0) AS cost_usd "
                "FROM usage_settlements "
                "WHERE service LIKE 'tool:%' AND occurred_at >= now() - make_interval(days => :days) "
                "GROUP BY service ORDER BY cost_usd DESC"
            ),
            {"days": max(1, min(int(days), 366))},
        )
    ).mappings().all()
    items: list[dict[str, Any]] = []
    for row in rows:
        calls = int(row["calls"])
        cost = _money(row["cost_usd"])
        items.append(
            {
                "tool": str(row["service"]).removeprefix("tool:"),
                "calls": calls,
                "cost_usd": str(cost),
                "avg_per_call_usd": str((cost / calls).quantize(Decimal("0.000000001"))) if calls else None,
            }
        )
    return items


async def tools_daily_limit_usd(session: AsyncSession) -> Decimal | None:
    """Дневной потолок на платные инструменты (None — без потолка)."""
    if not await roy_economy.cost_limits_enabled(session):
        return None
    if not await _has_table(session, "roy_economy_settings"):
        return None
    # Ключ таблицы — owner_id (не singleton_id): настройки живут по владельцу.
    value = await session.scalar(
        text("SELECT tools_daily_limit_usd FROM roy_economy_settings ORDER BY updated_at DESC LIMIT 1")
    )
    return None if value is None else _money(value)


async def tools_spent_today(session: AsyncSession) -> Decimal:
    """Сколько уже потрачено на инструменты за текущие сутки (UTC)."""
    if not await _has_table(session, "usage_settlements"):
        return Decimal(0)
    value = await session.scalar(
        text(
            "SELECT coalesce(sum(effective_cost_usd), 0) FROM usage_settlements "
            "WHERE service LIKE 'tool:%' AND occurred_at >= date_trunc('day', now())"
        )
    )
    return _money(value)
