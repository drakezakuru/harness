"""Клиентские хуки воркера: проверка бюджета до запуска и отправка расхода после задачи.

Модуль намеренно не трогает `roy_worker.Worker` напрямую: агент a14-worker владеет
этим файлом. Хуки вызываются из `Worker._start`/`_complete`/`_fail` одной строкой.
"""

from __future__ import annotations

import logging
import os
import uuid
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from swarmdeck.services import roy_budget, roy_usage_opencode

if TYPE_CHECKING:  # импорт только для типов: roy_worker импортирует этот модуль
    from swarmdeck.services.roy_worker import ActiveJob, RoyApi

log = logging.getLogger(__name__)

BUDGET_REASONS = {"budget_exceeded", "budget_unknown"}


async def check_before_launch(api: RoyApi, job_id: str) -> str | None:
    """Проверка на мастере. Возвращает `budget_exceeded`/`budget_unknown` или `None`.

    Старый мастер без маршрута не блокирует запуск: хук есть, но молчит.
    """
    method = getattr(api, "budget_check", None)
    if method is None:
        return None
    try:
        await method(job_id)
    except Exception as exc:  # noqa: BLE001 — RoyApiError без циклического импорта
        code = getattr(exc, "code", None)
        if code in BUDGET_REASONS:
            return code
        log.warning("budget check %s: %s", job_id, type(exc).__name__)
        return None
    return None


def _records_payload(job: ActiveJob, records: Any) -> list[dict[str, Any]]:
    payload: list[dict[str, Any]] = []
    for record in records:
        payload.append(
            {
                "event_key": record.event_key,
                "source": record.source,
                "model": record.model,
                "agent": record.agent or job.agent_name,
                "tokens_in": record.tokens_in,
                "tokens_out": record.tokens_out,
                "cache_read": record.cache_read,
                "cost_usd": None if record.cost_usd is None else str(record.cost_usd),
                "observed_at": record.observed_at.isoformat(),
                "reasoning": record.reasoning,
            }
        )
    return payload


async def settle_usage(api: RoyApi, job: ActiveJob, *, owner_id: uuid.UUID | None = None) -> None:
    """Разобрать `agent.log` через `roy_economy.parse_log_file` и отправить факты мастеру.

    Неизвестная цена остаётся `None`; дубли схлопываются по `(source, event_key)`.
    """
    method = getattr(api, "report_usage", None)
    if method is None or not job.log_file.exists():
        return
    wave_id = None
    raw_wave = getattr(job, "wave_id", None)
    if raw_wave:
        try:
            wave_id = uuid.UUID(str(raw_wave))
        except ValueError:
            wave_id = None
    # Основной источник — БД opencode: в `agent.log` счётчиков нет (TUI-вывод).
    # Лог остаётся резервом: если агент писал структурированный usage, он найдётся.
    records_source: list[Any] = []
    agent_dir = getattr(job, "agent_dir", None)
    # Настроенный вариант задачи — запасной источник: opencode пишет его не во всех
    # версиях, а расход без варианта не объясняет, куда ушли reasoning-токены.
    configured_reasoning = getattr(job, "reasoning", None) or None
    if agent_dir is not None:
        try:
            records_source = roy_usage_opencode.records_from_opencode_db(
                agent_dir,
                job_id=uuid.UUID(job.job_id),
                wave_id=wave_id,
                owner_id=owner_id,
                agent=job.agent_name,
                model=job.model,
                reasoning=configured_reasoning,
            )
        except Exception as exc:  # noqa: BLE001 — учёт не должен ломать завершение задачи
            log.warning("usage opencode.db %s: %s", job.job_id, type(exc).__name__)
    if not records_source:
        try:
            parsed = roy_budget.records_from_log(
                job.log_file,
                source="opencode",
                job_id=uuid.UUID(job.job_id),
                wave_id=wave_id,
                owner_id=owner_id,
                agent=job.agent_name,
                model=job.model,
            )
        except Exception as exc:  # noqa: BLE001 — учёт не должен ломать завершение задачи
            log.warning("usage parse %s: %s", job.job_id, type(exc).__name__)
            return
        records_source = list(parsed.records)
    if configured_reasoning:
        # Лог не знает про `--variant`: подставляем то, с чем задачу запустили.
        records_source = [
            record if record.reasoning else replace(record, reasoning=configured_reasoning)
            for record in records_source
        ]
    if not records_source:
        return
    overrides = roy_budget.load_price_overrides()
    priced = roy_budget.apply_pricing(tuple(records_source), overrides)
    records = _records_payload(job, priced)
    for start in range(0, len(records), 500):
        try:
            await method(job.job_id, records=records[start : start + 500])
        except Exception as exc:  # noqa: BLE001 — учёт не должен ломать завершение задачи
            log.warning("usage report %s: %s", job.job_id, type(exc).__name__)
            return


def budget_limit_from_env() -> str | None:
    """Лимит по умолчанию для запуска, если задача его не задала (не секрет)."""
    return os.environ.get("SWARMDECK_ROY_BUDGET_USD") or None
