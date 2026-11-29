"""Метрики ролей (сквозная фича «Метрики ролей», `архитектура/РОЛИ-2026-10-17.md`) → metrics.json для супервизора.

Источники:
- `reviewer.rework_ratio` — вердикты ревью в `tasks.params.review` (доля отчётов, ушедших на доработку);
- `scout.hit_rate` — `scout_candidates` (accepted из решённых);
- `uptime.latency_ms` — снимок uptime-сторожа (`services/uptime.py`), худший p95 по службам;
- `integrator.build_seconds`, `qa_runner.run_seconds`, `vault.live_key_share` — роли волн 1/3 ещё не
  подключены: сборщик отвечает честным «нет данных», а подающим интерфейсом служит JSONL-приёмник
  (`record_integrator_build` / `record_qa_run` / `record_vault_pool`). `vault` при живой БД читает
  `credentials` зоны `harvested` напрямую — хранилище ключей уже существует, роль vault-keeper его
  ещё не обслуживает.

Контракт metrics.json (читает супервизор, агент V): см. `report_payload`.
"""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.core import Task
from swarmdeck.core.models.credentials import CredentialRow
from swarmdeck.core.models.royal import ScoutCandidate
from swarmdeck.services.reviews import REVIEWED_ROLES
from swarmdeck.wire.types import format_time

SCHEMA_VERSION = "0.1"
DEFAULT_WINDOW = timedelta(days=7)
REVIEW_SCAN_LIMIT = 5000
SCOUT_SCAN_LIMIT = 10000
SAMPLE_READ_LIMIT = 10000

# Имена метрик — договор с супервизором (агент V); новые метрики добавляются сюда, а не ad-hoc.
M_REVIEWER_REWORK = "reviewer.rework_ratio"
M_SCOUT_HIT_RATE = "scout.hit_rate"
M_UPTIME_LATENCY = "uptime.latency_ms"
M_INTEGRATOR_BUILD = "integrator.build_seconds"
M_QA_RUN = "qa_runner.run_seconds"
M_VAULT_LIVE = "vault.live_key_share"

# Имена записей в приёмнике samples (подающий интерфейс для ролей, которых ещё нет).
S_INTEGRATOR_BUILD = "integrator.build"
S_QA_RUN = "qa_runner.run"
S_VAULT_POOL = "vault.pool"

_SAMPLE_NAME = re.compile(r"^[a-z][a-z0-9_.]{0,63}$")

# Вердикты ревью, в которых ревьюер завершил рассмотрение (знаменатель rework-доли); «pending»/«broken»
# в него не входят, «skipped» ревью не было — всё это честно считается в details.undecided.
_REVIEW_DECIDED = frozenset({"accepted", "rejected", "exhausted", "superseded", "rework"})
# Вердикты, означающие «ушло на доработку хотя бы раз» (числитель): rework — сейчас в доработке,
# superseded — исходный отчёт заменён доработанной версией.
_REVIEW_REWORKED = frozenset({"rework", "superseded"})


@dataclass(frozen=True)
class Metric:
    """Одна метрика в отчёте: значение или честное «нет данных» с причиной (выдуманных нулей нет)."""

    name: str
    status: str  # "ok" | "no_data"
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


def _no_data(name: str, unit: str, source: str, reason: str, **details: Any) -> Metric:
    return Metric(name=name, status="no_data", value=None, unit=unit, sample_size=0,
                  source=source, reason=reason, details=details)


# ----------------------------------------------------------------------------------------------
# Чистые вычисления (без БД и файлов): на них же смотрят тесты с фейковым журналом.
# ----------------------------------------------------------------------------------------------


def reviewer_rework(records: Iterable[Mapping[str, Any]]) -> Metric:
    """Rework-доля reviewer'а: доля отчётов, ушедших на доработку, среди получивших вердикт.

    Запись — `tasks.params.review` + флаг `rework_of` из params. Дочерние доработки (`rework_of`)
    исключены: один логический отчёт считается один раз. Итог по одной записи на вердикт; разбивка
    по состояниям — в details, чтобы «доля» не прятала состав (тихой потери записей нет).
    """
    by_state: dict[str, int] = {}
    decided = reworked = children = 0
    for record in records:
        state = str(record.get("state") or "")
        if record.get("rework_of"):
            children += 1
            continue
        by_state[state] = by_state.get(state, 0) + 1
        if state in _REVIEW_DECIDED:
            decided += 1
            if state in _REVIEW_REWORKED or _as_round(record.get("round")) > 0:
                reworked += 1
    if decided == 0:
        return _no_data(M_REVIEWER_REWORK, "ratio", "db:tasks.params.review",
                        "решённых ревью в окне нет", by_state=by_state, rework_children=children)
    return Metric(
        name=M_REVIEWER_REWORK, status="ok", value=round(reworked / decided, 4), unit="ratio",
        sample_size=decided, source="db:tasks.params.review",
        details={"decided": decided, "reworked": reworked, "by_state": by_state,
                 "rework_children": children},
    )


def _as_round(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def scout_hit_rate(statuses: Iterable[str]) -> Metric:
    """Hit-rate scout'а: accepted из решённых (accepted+ignored); «new» — ещё не решённые."""
    by_status: dict[str, int] = {}
    for status in statuses:
        key = str(status)
        by_status[key] = by_status.get(key, 0) + 1
    accepted, ignored = by_status.get("accepted", 0), by_status.get("ignored", 0)
    decided = accepted + ignored
    if decided == 0:
        return _no_data(M_SCOUT_HIT_RATE, "ratio", "db:scout_candidates",
                        "решённых кандидатов нет", by_status=by_status)
    return Metric(
        name=M_SCOUT_HIT_RATE, status="ok", value=round(accepted / decided, 4), unit="ratio",
        sample_size=decided, source="db:scout_candidates",
        details={"accepted": accepted, "ignored": ignored, "by_status": by_status},
    )


def uptime_latency(status_payload: Mapping[str, Any] | None) -> Metric:
    """Латентность uptime-сторожа: значение — худший p95 по службам окна; состав — в details."""
    services = (status_payload or {}).get("services")
    if not isinstance(services, list) or not services:
        return _no_data(M_UPTIME_LATENCY, "ms", "uptime-status", "снимок uptime пуст или не писался")
    per_service: dict[str, Any] = {}
    p95_values: list[float] = []
    degraded: list[str] = []
    for item in services:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        latency = item.get("latency") if isinstance(item.get("latency"), dict) else {}
        p95 = latency.get("p95_ms")
        per_service[name] = {
            "state": item.get("state"),
            "p95_ms": p95,
            "avg_ms": latency.get("avg_ms"),
            "samples": item.get("samples", 0),
        }
        if isinstance(p95, int | float) and not isinstance(p95, bool):
            p95_values.append(float(p95))
        if item.get("state") in ("degraded", "down"):
            degraded.append(name)
    if not p95_values:
        return _no_data(M_UPTIME_LATENCY, "ms", "uptime-status",
                        "в снимке нет измеренной латентности", services=per_service)
    return Metric(
        name=M_UPTIME_LATENCY, status="ok", value=round(max(p95_values), 1), unit="ms",
        sample_size=len(p95_values), source="uptime-status",
        details={"overall": status_payload.get("overall"), "p95_max": max(p95_values),
                 "services": per_service, "degraded": degraded},
    )


def vault_live_share(counts: Mapping[str, int]) -> Metric:
    """Доля живых ключей хранилища (зона harvested): healthy из всех добытых."""
    by_health = {str(k): int(v) for k, v in counts.items() if isinstance(v, int) and v >= 0}
    total = sum(by_health.values())
    if total == 0:
        return _no_data(M_VAULT_LIVE, "ratio", "db:credentials[harvested]",
                        "добытых ключей ещё нет", by_health=by_health)
    healthy = by_health.get("healthy", 0)
    return Metric(
        name=M_VAULT_LIVE, status="ok", value=round(healthy / total, 4), unit="ratio",
        sample_size=total, source="db:credentials[harvested]",
        details={"healthy": healthy, "total": total, "by_health": by_health},
    )


def _timing_metric(name: str, unit: str, source: str, samples: list[Mapping[str, Any]]) -> Metric:
    """Сводка по выборке длительностей (сборки, прогоны): среднее + min/max/last в details."""
    values = [float(s["value"]) for s in samples]
    if not values:
        return _no_data(name, unit, source, "подающий интерфейс есть, записей в окне пока нет")
    return Metric(
        name=name, status="ok", value=round(sum(values) / len(values), 3), unit=unit,
        sample_size=len(values), source=source,
        details={"min": min(values), "max": max(values), "last": values[-1]},
    )


# ----------------------------------------------------------------------------------------------
# Приёмник samples (JSONL): подающий интерфейс для метрик, чьи роли ещё не подключены.
# ----------------------------------------------------------------------------------------------


def record_sample(
    path: str | Path,
    name: str,
    value: float,
    *,
    at: datetime | None = None,
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Добавляет запись в приёмник (append-only JSONL). Бросает ValueError на мусоре — молчаливой
    подмены «непонятного значения» нулём нет."""
    if not _SAMPLE_NAME.fullmatch(name):
        raise ValueError("имя метрики: латиница, цифры, _, . — до 64 символов")
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError("value: конечное число")
    record = {
        "ts": format_time(at or datetime.now(UTC)),
        "name": name,
        "value": float(value),
        "details": dict(details or {}),
    }
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    return record


def record_integrator_build(
    path: str | Path, seconds: float, *, at: datetime | None = None, build: str | None = None
) -> dict[str, Any]:
    """Интерфейс подачи для integrator'а: одна сборка — одна запись (длительность в секундах)."""
    if seconds < 0:
        raise ValueError("seconds: >= 0")
    return record_sample(path, S_INTEGRATOR_BUILD, seconds, at=at,
                         details={"build": build} if build else None)


def record_qa_run(
    path: str | Path, seconds: float, *, passed: int | None = None, failed: int | None = None,
    at: datetime | None = None,
) -> dict[str, Any]:
    """Интерфейс подачи для qa-runner'а: прогон — запись (длительность; passed/failed — в details)."""
    if seconds < 0:
        raise ValueError("seconds: >= 0")
    for label, count in (("passed", passed), ("failed", failed)):
        if count is not None and (not isinstance(count, int) or isinstance(count, bool) or count < 0):
            raise ValueError(f"{label}: целое >= 0 или None")
    details = {k: v for k, v in (("passed", passed), ("failed", failed)) if v is not None}
    return record_sample(path, S_QA_RUN, seconds, at=at, details=details)


def record_vault_pool(path: str | Path, alive: int, total: int, *, at: datetime | None = None) -> dict[str, Any]:
    """Интерфейс подачи для vault-keeper'а: снимок пула (сколько ключей живо из скольких)."""
    if not isinstance(alive, int) or not isinstance(total, int) or isinstance(alive, bool) or isinstance(total, bool):
        raise ValueError("alive/total: целые")
    if not 0 <= alive <= total:
        raise ValueError("нужно 0 <= alive <= total")
    return record_sample(path, S_VAULT_POOL, alive / total if total else 0.0, at=at,
                         details={"alive": alive, "total": total})


def read_samples(
    path: str | Path,
    name: str | None = None,
    *,
    since: datetime | None = None,
    limit: int = SAMPLE_READ_LIMIT,
) -> tuple[list[dict[str, Any]], int]:
    """Читает записи приёмника новые → старые не нужны: порядок файла. Битые строки пропускаются
    и честно считаются (второй элемент результата); отсутствующий файл — пусто, а не ошибка."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return [], 0
    skipped = 0
    found: list[dict[str, Any]] = []
    for line in lines[-limit:]:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            skipped += 1
            continue
        if not isinstance(record, dict) or not isinstance(record.get("name"), str):
            skipped += 1
            continue
        if not isinstance(record.get("value"), int | float) or isinstance(record.get("value"), bool):
            skipped += 1
            continue
        if name is not None and record["name"] != name:
            continue
        if since is not None and not _after(record.get("ts"), since):
            continue
        found.append(record)
    return found, skipped


def _after(ts: Any, since: datetime) -> bool:
    """Запись в окне? Битая дата не врёт в окно: такая запись просто не попадает."""
    if not isinstance(ts, str):
        return False
    try:
        moment = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return False
    if moment.tzinfo is None:
        return False
    return moment >= since


def _store_timing(path: str | Path | None, sample_name: str, metric_name: str,
                  unit: str, since: datetime) -> Metric:
    if path is None:
        return _no_data(metric_name, unit, f"samples:{sample_name}", "приёмник samples не настроен")
    samples, skipped = read_samples(path, sample_name, since=since)
    metric = _timing_metric(metric_name, unit, f"samples:{sample_name}", samples)
    if skipped:
        metric.details["skipped_lines"] = skipped  # битые строки не растворяются молча
    return metric


def _store_vault(path: str | Path | None, since: datetime) -> Metric:
    """Vault из приёмника: пул — это снимок, поэтому берётся ПОСЛЕДНЯЯ запись окна, а не среднее."""
    if path is None:
        return _no_data(M_VAULT_LIVE, "ratio", f"samples:{S_VAULT_POOL}", "приёмник samples не настроен")
    samples, skipped = read_samples(path, S_VAULT_POOL, since=since)
    if not samples:
        return _no_data(M_VAULT_LIVE, "ratio", f"samples:{S_VAULT_POOL}",
                        "подающий интерфейс есть, записей в окне пока нет")
    latest = samples[-1]
    details = dict(latest.get("details") or {})
    if skipped:
        details["skipped_lines"] = skipped
    return Metric(name=M_VAULT_LIVE, status="ok", value=round(float(latest["value"]), 4),
                  unit="ratio", sample_size=len(samples), source=f"samples:{S_VAULT_POOL}",
                  details=details)


# ----------------------------------------------------------------------------------------------
# Извлечение из БД (журнал/артефакты ролей волны 0).
# ----------------------------------------------------------------------------------------------


async def _fetch_review_records(session: AsyncSession, since: datetime) -> tuple[list[dict[str, Any]], bool]:
    """Вердикты ревью из `tasks.params.review` за окно; лимит выборки объявляется флагом truncated."""
    rows = (
        await session.execute(
            select(Task.params)
            .where(
                Task.role.in_(REVIEWED_ROLES),
                Task.params.has_key("review"),  # noqa: W601 — JSONB-оператор SQLAlchemy
                Task.updated_at >= since,
            )
            .order_by(Task.updated_at)
            .limit(REVIEW_SCAN_LIMIT + 1)
        )
    ).scalars().all()
    truncated = len(rows) > REVIEW_SCAN_LIMIT
    records: list[dict[str, Any]] = []
    for params in rows[:REVIEW_SCAN_LIMIT]:
        if not isinstance(params, dict):
            continue
        review = params.get("review")
        if not isinstance(review, dict):
            continue
        records.append({
            "state": review.get("state"),
            "round": review.get("round", 0),
            "rework_of": params.get("rework_of"),
        })
    return records, truncated


async def _fetch_scout_statuses(session: AsyncSession) -> tuple[list[str], bool]:
    rows = (
        await session.execute(select(ScoutCandidate.status).limit(SCOUT_SCAN_LIMIT + 1))
    ).scalars().all()
    return [str(s) for s in rows[:SCOUT_SCAN_LIMIT]], len(rows) > SCOUT_SCAN_LIMIT


async def _fetch_vault_counts(session: AsyncSession) -> dict[str, int]:
    rows = await session.execute(
        select(CredentialRow.health, func.count())
        .where(CredentialRow.zone == "harvested")
        .group_by(CredentialRow.health)
    )
    return {str(health): int(count) for health, count in rows.all()}


# ----------------------------------------------------------------------------------------------
# Сборка отчёта.
# ----------------------------------------------------------------------------------------------


async def collect_metrics(
    session: AsyncSession | None = None,
    *,
    uptime_status: Mapping[str, Any] | None = None,
    store_path: str | Path | None = None,
    now: datetime | None = None,
    window: timedelta = DEFAULT_WINDOW,
) -> dict[str, Any]:
    """Собирает все метрики в отчёт контракта metrics.json.

    Источник, которого нет (БД не передана, снимок uptime не писался, приёмник пуст), даёт
    `status="no_data"` с причиной — супервизор отличает «нет данных» от «ноль».
    """
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        raise ValueError("now: только aware datetime")
    since = moment - window
    metrics: dict[str, Metric] = {}

    if session is not None:
        records, truncated = await _fetch_review_records(session, since)
        metric = reviewer_rework(records)
        if truncated:
            metric.details["truncated"] = True
        metrics[M_REVIEWER_REWORK] = metric

        statuses, truncated = await _fetch_scout_statuses(session)
        metric = scout_hit_rate(statuses)
        if truncated:
            metric.details["truncated"] = True
        metrics[M_SCOUT_HIT_RATE] = metric

        metrics[M_VAULT_LIVE] = vault_live_share(await _fetch_vault_counts(session))
    else:
        metrics[M_REVIEWER_REWORK] = _no_data(
            M_REVIEWER_REWORK, "ratio", "db:tasks.params.review", "нет подключения к БД")
        metrics[M_SCOUT_HIT_RATE] = _no_data(
            M_SCOUT_HIT_RATE, "ratio", "db:scout_candidates", "нет подключения к БД")
        metrics[M_VAULT_LIVE] = _store_vault(store_path, since)

    metrics[M_UPTIME_LATENCY] = uptime_latency(uptime_status)
    metrics[M_INTEGRATOR_BUILD] = _store_timing(
        store_path, S_INTEGRATOR_BUILD, M_INTEGRATOR_BUILD, "s", since)
    metrics[M_QA_RUN] = _store_timing(store_path, S_QA_RUN, M_QA_RUN, "s", since)

    return report_payload(metrics, now=moment, window=window)


def report_payload(
    metrics: Mapping[str, Metric], *, now: datetime, window: timedelta = DEFAULT_WINDOW
) -> dict[str, Any]:
    """Контракт metrics.json для супервизора (агент V)."""
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": format_time(now),
        "window_seconds": int(window.total_seconds()),
        "metrics": {name: metric.to_dict() for name, metric in sorted(metrics.items())},
    }


def write_metrics(path: str | Path, report: Mapping[str, Any]) -> None:
    """Пишет metrics.json атомарно (tmp + replace): супервизор не читает половину файла."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(report, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.replace(tmp, target)
