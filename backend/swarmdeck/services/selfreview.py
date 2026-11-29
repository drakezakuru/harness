"""Недельный self-review роя: failed/cancelled, причины, стоимость и 3–5 предложений.

Модуль намеренно не меняет общие файлы (`api/app.py`, `services/jobs.py`, `config.py`,
`doctor.py`, `commanding.py`). Рабочий вариант — отдельный CLI
`python -m swarmdeck.selfreview`, который запускается systemd-таймером; точка
подключения к встроенному планировщику описана в отчёте агента.

Отчёт сохраняется:
* файлом (каталог из `SWARMDECK_SELFREVIEW_DIR` или `--out-dir`);
* артефактом `owner_private` в штатном хранилище, если заданы `SWARMDECK_ARTIFACT_DIR`
  и `SWARMDECK_OWNER_ID` (или `--artifact-dir` / `--owner-id`).

Все запросы к БД — только чтение. Никаких UPDATE/DELETE. Секреты не читаются и не
печатаются: строки подключения берутся из окружения/файла 600 и в отчёт не попадают.
"""

from __future__ import annotations

import os
import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dontdo.guards.secrets import redact_text
from swarmdeck.core.models.core import Task
from swarmdeck.core.models.journal import SessionRun
from swarmdeck.core.models.usage import UsageEventRow, UsageSettlement
from swarmdeck.wire.enums import TaskState

WINDOW_DAYS = 7
MAX_SUGGESTIONS = 5
MIN_SUGGESTIONS = 3
MAX_SAMPLE_REASON = 240
MAX_GOAL_PREVIEW = 110
ZERO = Decimal("0")


# --------------------------------------------------------------------------------------
# Данные
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskIssue:
    """Одна failed/cancelled задача с причиной и стоимостью за окно."""

    task_id: str
    role: str
    state: str
    goal: str
    reason: str
    cost_usd: Decimal = ZERO
    updated_at: datetime | None = None


@dataclass(frozen=True)
class CostLine:
    key: str
    cost_usd: Decimal
    calls: int


@dataclass(frozen=True)
class ReasonLine:
    label: str
    count: int
    cost_usd: Decimal
    samples: tuple[str, ...] = ()


@dataclass(frozen=True)
class Suggestion:
    key: str
    title: str
    why: str
    action: str
    priority: int


@dataclass(frozen=True)
class SelfReviewSnapshot:
    since: datetime
    until: datetime
    generated_at: datetime
    tasks_created: int = 0
    tasks_done: int = 0
    failed: tuple[TaskIssue, ...] = ()
    cancelled: tuple[TaskIssue, ...] = ()
    runs: Mapping[str, int] = field(default_factory=dict)
    total_cost_usd: Decimal = ZERO
    failed_cost_usd: Decimal = ZERO
    cancelled_cost_usd: Decimal = ZERO
    pending_liability_usd: Decimal = ZERO
    unknown_cost_calls: int = 0
    cost_by_model: tuple[CostLine, ...] = ()
    cost_by_role: tuple[CostLine, ...] = ()
    cost_by_service: tuple[CostLine, ...] = ()
    source: str = "db"

    @property
    def failed_count(self) -> int:
        return len(self.failed)

    @property
    def cancelled_count(self) -> int:
        return len(self.cancelled)

    @property
    def terminal_count(self) -> int:
        return self.tasks_done + self.failed_count + self.cancelled_count

    @property
    def failure_rate(self) -> float:
        if self.terminal_count == 0:
            return 0.0
        return self.failed_count / self.terminal_count

    @property
    def cancellation_rate(self) -> float:
        if self.terminal_count == 0:
            return 0.0
        return self.cancelled_count / self.terminal_count


# --------------------------------------------------------------------------------------
# Классификация причин
# --------------------------------------------------------------------------------------

# Порядок важен: более конкретные причины проверяются раньше общих.
_REASON_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Ключ/авторизация", ("401", "403", "unauthor", "forbidden", "invalid api key", "api key", "credential", "authoriz", "auth ", "токен", "token expired", "ключ истёк", "ключ просроч", "ключ не")),
    ("Лимит/квота", ("429", "rate limit", "ratelimit", "too many requests", "quota", "квот", "лимит запрос", "usage limit")),
    ("Бюджет/деньги", ("budget", "бюджет", "insufficient", "balance", "недостаточно средств", "резерв", "cost limit", "spending")),
    # Сеть проверяется раньше таймаута: «DNS timeout»/«connection timeout» — это сеть.
    ("Сеть/DNS", ("network", "сеть", "dns", "connection", "connect", "unreachable", "tls", "ssl", "proxy", "прокси", "econn", "socket")),
    ("Таймаут/зависание", ("timeout", "timed out", "таймаут", "превышено время", "deadline", "hang", "завис", "долго не отвечает")),
    ("Валидация/контракт", ("validation", "invalid", "невалид", "schema", "pydantic", "contract", "контракт", "bad request", "400")),
    ("Не найдено", ("not found", "not_found", "404", "не найден", "no such")),
    ("Зависимость недоступна", ("dependency", "unavailable", "недоступ", "service down", "503", "502", "bad gateway")),
    ("Крах/исключение", ("traceback", "exception", "internal", "panic", "crash", "упал", "исключен", "500", "bug")),
    ("Отменено владельцем/системой", ("cancelled", "canceled", "отмен", "остановлен", "stopped by", "stop_epoch")),
)



def classify_reason(reason: str | None) -> str:
    """Сводит свободный текст причины к устойчивой метке для группировки."""

    text = " ".join((reason or "").split())
    if not text:
        return "Причина не указана"
    lowered = text.lower()
    for label, needles in _REASON_RULES:
        if any(needle in lowered for needle in needles):
            return label
    return "Прочее"


def _normalize_reason_key(reason: str) -> str:
    """Ключ для поиска повторов: без чисел, UUID, путей и адресов."""

    text = (reason or "").lower()
    text = re.sub(r"[0-9a-f]{8}-[0-9a-f-]{27,}", "<id>", text)
    text = re.sub(r"\b\d+(?:[.,]\d+)?\b", "<n>", text)
    text = re.sub(r"https?://\S+", "<url>", text)
    text = re.sub(r"/[\w./-]{3,}", "<path>", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:160]


def _sample(reason: str) -> str:
    one = " ".join((reason or "").split())
    if len(one) <= MAX_SAMPLE_REASON:
        return one
    return one[: MAX_SAMPLE_REASON - 1] + "…"


# --------------------------------------------------------------------------------------
# Сбор из PostgreSQL
# --------------------------------------------------------------------------------------


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _decimal(value: Any) -> Decimal:
    if value is None:
        return ZERO
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return ZERO


async def _task_costs(
    session: AsyncSession,
    task_ids: Sequence[uuid.UUID],
    *,
    since: datetime,
    until: datetime,
) -> dict[uuid.UUID, Decimal]:
    if not task_ids:
        return {}
    # distinct отсекает несколько событий одной попытки (revisions/corrections).
    mapping = (
        select(UsageEventRow.task_id, UsageEventRow.attempt_id)
        .where(
            UsageEventRow.task_id.in_(task_ids),
            UsageEventRow.entry_kind == "attempt_final",
        )
        .distinct()
        .subquery()
    )
    rows = (
        await session.execute(
            select(
                mapping.c.task_id,
                func.coalesce(func.sum(UsageSettlement.effective_cost_usd), 0),
            )
            .join(UsageSettlement, UsageSettlement.attempt_id == mapping.c.attempt_id)
            .where(
                UsageSettlement.occurred_at >= since,
                UsageSettlement.occurred_at < until,
            )
            .group_by(mapping.c.task_id)
        )
    ).all()
    return {row[0]: _decimal(row[1]) for row in rows}


async def _breakdown(
    session: AsyncSession,
    column: Any,
    *,
    since: datetime,
    until: datetime,
    limit: int = 10,
) -> tuple[CostLine, ...]:
    cost = func.coalesce(func.sum(UsageSettlement.effective_cost_usd), 0)
    rows = (
        await session.execute(
            select(column, cost, func.count())
            .where(
                UsageSettlement.occurred_at >= since,
                UsageSettlement.occurred_at < until,
            )
            .group_by(column)
            .order_by(cost.desc(), func.count().desc())
            .limit(limit)
        )
    ).all()
    return tuple(
        CostLine(key=str(row[0] or "—"), cost_usd=_decimal(row[1]), calls=int(row[2]))
        for row in rows
    )


async def collect_snapshot(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    days: int = WINDOW_DAYS,
) -> SelfReviewSnapshot:
    """Читает агрегаты за скользящее окно `days` (по умолчанию 7 суток)."""

    moment = _as_utc(now or datetime.now(UTC))
    since = moment - timedelta(days=days)
    until = moment

    tasks_created = int(
        await session.scalar(
            select(func.count()).select_from(Task).where(Task.created_at >= since, Task.created_at < until)
        )
        or 0
    )
    tasks_done = int(
        await session.scalar(
            select(func.count())
            .select_from(Task)
            .where(
                Task.state == TaskState.done.value,
                Task.updated_at >= since,
                Task.updated_at < until,
            )
        )
        or 0
    )

    reason_expr = Task.result["reason"].astext
    issue_rows = (
        await session.execute(
            select(Task.id, Task.role, Task.state, Task.goal, reason_expr, Task.updated_at)
            .where(
                Task.state.in_((TaskState.failed.value, TaskState.cancelled.value)),
                Task.updated_at >= since,
                Task.updated_at < until,
            )
            .order_by(Task.updated_at.desc())
        )
    ).all()
    issue_ids = [row[0] for row in issue_rows]
    costs = await _task_costs(session, issue_ids, since=since, until=until)

    failed: list[TaskIssue] = []
    cancelled: list[TaskIssue] = []
    for task_id, role, state, goal, reason, updated_at in issue_rows:
        issue = TaskIssue(
            task_id=str(task_id),
            role=str(role or "—"),
            state=str(state),
            goal=_sample(str(goal or "")),
            reason=_sample(str(reason or "")),
            cost_usd=costs.get(task_id, ZERO),
            updated_at=_as_utc(updated_at) if updated_at is not None else None,
        )
        (failed if state == TaskState.failed.value else cancelled).append(issue)

    run_rows = (
        await session.execute(
            select(SessionRun.outcome, func.count())
            .where(
                SessionRun.outcome.is_not(None),
                SessionRun.finished_at >= since,
                SessionRun.finished_at < until,
            )
            .group_by(SessionRun.outcome)
        )
    ).all()
    runs = {str(outcome): int(count) for outcome, count in run_rows if outcome is not None}

    total_cost = _decimal(
        await session.scalar(
            select(func.coalesce(func.sum(UsageSettlement.effective_cost_usd), 0)).where(
                UsageSettlement.occurred_at >= since,
                UsageSettlement.occurred_at < until,
            )
        )
    )
    pending = _decimal(
        await session.scalar(
            select(func.coalesce(func.sum(UsageSettlement.pending_liability_usd), 0)).where(
                UsageSettlement.occurred_at >= since,
                UsageSettlement.occurred_at < until,
            )
        )
    )
    unknown_cost_calls = int(
        await session.scalar(
            select(func.count())
            .select_from(UsageSettlement)
            .where(
                UsageSettlement.occurred_at >= since,
                UsageSettlement.occurred_at < until,
                UsageSettlement.effective_cost_usd.is_(None),
            )
        )
        or 0
    )

    by_model = await _breakdown(session, UsageSettlement.model, since=since, until=until)
    by_role = await _breakdown(session, UsageSettlement.agent_role, since=since, until=until)
    by_service = await _breakdown(session, UsageSettlement.service, since=since, until=until)

    return SelfReviewSnapshot(
        since=since,
        until=until,
        generated_at=moment,
        tasks_created=tasks_created,
        tasks_done=tasks_done,
        failed=tuple(failed),
        cancelled=tuple(cancelled),
        runs=runs,
        total_cost_usd=total_cost,
        failed_cost_usd=sum((item.cost_usd for item in failed), ZERO),
        cancelled_cost_usd=sum((item.cost_usd for item in cancelled), ZERO),
        pending_liability_usd=pending,
        unknown_cost_calls=unknown_cost_calls,
        cost_by_model=by_model,
        cost_by_role=by_role,
        cost_by_service=by_service,
        source="db",
    )


# --------------------------------------------------------------------------------------
# Офлайн-снимок (для прогона без БД и для тестов)
# --------------------------------------------------------------------------------------


def _dt(value: Any, fallback: datetime | None = None) -> datetime:
    if isinstance(value, datetime):
        return _as_utc(value)
    if isinstance(value, str) and value:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return _as_utc(parsed)
    if fallback is not None:
        return fallback
    raise ValueError("datetime_required")


def _issue_from_dict(raw: Mapping[str, Any]) -> TaskIssue:
    return TaskIssue(
        task_id=str(raw.get("task_id") or ""),
        role=str(raw.get("role") or "—"),
        state=str(raw.get("state") or "failed"),
        goal=_sample(str(raw.get("goal") or "")),
        reason=_sample(str(raw.get("reason") or "")),
        cost_usd=_decimal(raw.get("cost_usd")),
        updated_at=_dt(raw["updated_at"]) if raw.get("updated_at") else None,
    )


def _cost_line(raw: Mapping[str, Any]) -> CostLine:
    return CostLine(
        key=str(raw.get("key") or "—"),
        cost_usd=_decimal(raw.get("cost_usd")),
        calls=int(raw.get("calls") or 0),
    )


def snapshot_from_mapping(raw: Mapping[str, Any], *, source: str = "input") -> SelfReviewSnapshot:
    """Собирает снимок из JSON. Формат совпадает с `snapshot_to_mapping`."""

    now = _dt(raw.get("generated_at") or raw.get("until"))
    since = _dt(raw["since"]) if raw.get("since") else now - timedelta(days=WINDOW_DAYS)
    until = _dt(raw["until"]) if raw.get("until") else now
    return SelfReviewSnapshot(
        since=since,
        until=until,
        generated_at=now,
        tasks_created=int(raw.get("tasks_created") or 0),
        tasks_done=int(raw.get("tasks_done") or 0),
        failed=tuple(_issue_from_dict(item) for item in raw.get("failed") or ()),
        cancelled=tuple(_issue_from_dict(item) for item in raw.get("cancelled") or ()),
        runs={str(key): int(value) for key, value in (raw.get("runs") or {}).items()},
        total_cost_usd=_decimal(raw.get("total_cost_usd")),
        failed_cost_usd=_decimal(raw.get("failed_cost_usd")),
        cancelled_cost_usd=_decimal(raw.get("cancelled_cost_usd")),
        pending_liability_usd=_decimal(raw.get("pending_liability_usd")),
        unknown_cost_calls=int(raw.get("unknown_cost_calls") or 0),
        cost_by_model=tuple(_cost_line(item) for item in raw.get("cost_by_model") or ()),
        cost_by_role=tuple(_cost_line(item) for item in raw.get("cost_by_role") or ()),
        cost_by_service=tuple(_cost_line(item) for item in raw.get("cost_by_service") or ()),
        source=source,
    )


def snapshot_to_mapping(snapshot: SelfReviewSnapshot) -> dict[str, Any]:
    """Машиночитаемый вид отчёта (пишется рядом с markdown как `.json`)."""

    def issue(item: TaskIssue) -> dict[str, Any]:
        return {
            "task_id": item.task_id,
            "role": item.role,
            "state": item.state,
            "goal": item.goal,
            "reason": item.reason,
            "cost_usd": str(item.cost_usd),
            "updated_at": item.updated_at.isoformat() if item.updated_at else None,
        }

    def line(item: CostLine) -> dict[str, Any]:
        return {"key": item.key, "cost_usd": str(item.cost_usd), "calls": item.calls}

    return {
        "since": snapshot.since.isoformat(),
        "until": snapshot.until.isoformat(),
        "generated_at": snapshot.generated_at.isoformat(),
        "tasks_created": snapshot.tasks_created,
        "tasks_done": snapshot.tasks_done,
        "failed": [issue(item) for item in snapshot.failed],
        "cancelled": [issue(item) for item in snapshot.cancelled],
        "runs": dict(snapshot.runs),
        "total_cost_usd": str(snapshot.total_cost_usd),
        "failed_cost_usd": str(snapshot.failed_cost_usd),
        "cancelled_cost_usd": str(snapshot.cancelled_cost_usd),
        "pending_liability_usd": str(snapshot.pending_liability_usd),
        "unknown_cost_calls": snapshot.unknown_cost_calls,
        "cost_by_model": [line(item) for item in snapshot.cost_by_model],
        "cost_by_role": [line(item) for item in snapshot.cost_by_role],
        "cost_by_service": [line(item) for item in snapshot.cost_by_service],
        "source": snapshot.source,
    }


# --------------------------------------------------------------------------------------
# Причины и предложения
# --------------------------------------------------------------------------------------


def reason_lines(snapshot: SelfReviewSnapshot) -> tuple[ReasonLine, ...]:
    """Группирует причины failed/cancelled, сохраняя примеры и стоимость."""

    issues = (*snapshot.failed, *snapshot.cancelled)
    counts: Counter[str] = Counter()
    costs: defaultdict[str, Decimal] = defaultdict(lambda: ZERO)
    samples: defaultdict[str, list[str]] = defaultdict(list)
    seen: defaultdict[str, set[str]] = defaultdict(set)
    for item in issues:
        label = classify_reason(item.reason)
        counts[label] += 1
        costs[label] += item.cost_usd
        key = _normalize_reason_key(item.reason) or item.reason
        if key not in seen[label] and len(samples[label]) < 3:
            seen[label].add(key)
            samples[label].append(item.reason or "Причина не указана")
    ordered = sorted(counts, key=lambda label: (counts[label], costs[label]), reverse=True)
    return tuple(
        ReasonLine(label=label, count=counts[label], cost_usd=costs[label], samples=tuple(samples[label]))
        for label in ordered
    )


_ACTION_BY_REASON: dict[str, tuple[str, str, int]] = {
    "Ключ/авторизация": (
        "Проверить ключи и включить предупреждения о сроке",
        "Сверить 401/403 по журналу, проверить срок и лимиты ключей; напоминания за 14/7/1 день уже есть — убедиться, что они доходят.",
        95,
    ),
    "Лимит/квота": (
        "Снизить параллелизм и добавить очередь на 429",
        "Ограничить число одновременных вызовов проблемной модели/сервиса и включить backoff с джиттером; квоту проверять до запуска ветки.",
        88,
    ),
    "Таймаут/зависание": (
        "Разбить долгие задачи на чекпойнты и сократить шаг",
        "Для ролей с таймаутами уменьшить объём шага, сохранять чекпойнт после каждого этапа и поднимать watchdog раньше.",
        92,
    ),
    "Бюджет/деньги": (
        "Проверить резервы и останавливать ветку раньше",
        "Сверить резервы с фактическим списанием; при исчерпании бюджета переводить ветку в waiting, а не в failed.",
        90,
    ),
    "Сеть/DNS": (
        "Добавить проверку готовности сети и повтор с backoff",
        "Перед сетевым шагом проверять readiness; для временных ошибок делать 2–3 повтора с паузой, постоянные — в карантин.",
        82,
    ),
    "Валидация/контракт": (
        "Уточнить контракт и промпт роли",
        "Найти повторяющиеся поля/форматы в ошибках, добавить пример в промпт-бандл роли и проверять ответ схемой до сохранения.",
        74,
    ),
    "Не найдено": (
        "Проверять входные ссылки/ID до запуска",
        "Добавлять preflight для источников и артефактов: 404 не должен доходить до платного шага.",
        62,
    ),
    "Зависимость недоступна": (
        "Проверять зависимости перед запуском",
        "Включить readiness-проверку БД/мостов/песочницы в preflight; при недоступности ставить задачу в waiting, а не тратить попытки.",
        78,
    ),
    "Крах/исключение": (
        "Добавить preflight и собрать traceback",
        "Проверить повторяемость по роли и модели, сохранить traceback в артефакт и закрыть баг до следующей волны.",
        84,
    ),
    "Отменено владельцем/системой": (
        "Собирать причину отмены и уменьшить лишний spawn",
        "Ввести короткие шаблоны причин отмены; если отмены массовые — сократить автоматический spawn и спрашивать подтверждение.",
        68,
    ),
    "Причина не указана": (
        "Требовать причину у failed-задачи",
        "Не принимать failed без непустого reason (это уже проверяется в finish_task); проверить обходные пути завершения.",
        70,
    ),
    "Прочее": (
        "Разобрать неклассифицированные причины вручную",
        "Выбрать 3–5 самых частых текстов и добавить для них правило классификации или исправление в роли.",
        40,
    ),
}


def _percent(part: float, whole: float) -> float:
    return 0.0 if whole <= 0 else 100.0 * part / whole


def build_suggestions(snapshot: SelfReviewSnapshot) -> tuple[Suggestion, ...]:
    """Детерминированно выбирает 3–5 улучшений по данным недели."""

    candidates: dict[str, Suggestion] = {}
    lines = reason_lines(snapshot)

    def add(suggestion: Suggestion) -> None:
        candidates[suggestion.key] = suggestion

    # 1. Причины: до трёх верхних групп.
    for line in lines[:6]:
        title, action, priority = _ACTION_BY_REASON.get(
            line.label,
            ("Разобрать повторяющуюся причину", "Открыть журнал по выборке и устранить корень.", 45),
        )
        add(
            Suggestion(
                key=f"reason:{line.label}",
                title=title,
                why=f"«{line.label}» — {line.count} из {snapshot.failed_count + snapshot.cancelled_count} "
                f"failed/cancelled, стоимость ${_money(line.cost_usd)}.",
                action=action,
                priority=priority + min(line.count, 9),
            )
        )

    # 2. Доля провалов.
    if snapshot.terminal_count >= 5 and snapshot.failure_rate > 0.25:
        add(
            Suggestion(
                key="failure_rate",
                title="Ввести preflight и лимит повторов для проблемных ролей",
                why=f"Доля failed {_percent(snapshot.failure_rate, 1):.0f}% при {snapshot.terminal_count} "
                "терминальных задачах — выше порога 25%.",
                action="Для ролей с наибольшей долей провалов добавить проверку входа/готовности и не больше "
                "2 повторов подряд; после — в карантин с разбором.",
                priority=86,
            )
        )

    # 3. Стоимость провалов.
    if snapshot.total_cost_usd > ZERO and snapshot.failed_cost_usd / snapshot.total_cost_usd > Decimal("0.25"):
        add(
            Suggestion(
                key="failed_cost",
                title="Останавливать убыточные ветки раньше",
                why=f"На failed-задачи ушло ${_money(snapshot.failed_cost_usd)} из ${_money(snapshot.total_cost_usd)} "
                f"({_percent(float(snapshot.failed_cost_usd / snapshot.total_cost_usd), 1):.0f}% расхода).",
                action="Снизить потолок шагов/токенов для этих ролей и проверять промежуточный результат после "
                "каждого дорогого шага; при отсутствии прогресса — стоп ветки.",
                priority=87,
            )
        )

    # 4. Неизвестная стоимость.
    if snapshot.unknown_cost_calls > 0 or snapshot.pending_liability_usd > ZERO:
        add(
            Suggestion(
                key="unknown_cost",
                title="Закрывать unknown-вызовы сверкой, а не нулём",
                why=f"За неделю {snapshot.unknown_cost_calls} вызов(ов) без effective_cost; "
                f"pending liability ${_money(snapshot.pending_liability_usd)}.",
                action="Провести сверку с провайдером по этим попыткам и записать корректирующее событие; "
                "не освобождать резерв unknown-вызова по таймеру.",
                priority=89,
            )
        )

    # 5. Концентрация расхода на модели.
    if snapshot.cost_by_model and snapshot.total_cost_usd > Decimal("1"):
        top = snapshot.cost_by_model[0]
        share = float(top.cost_usd / snapshot.total_cost_usd)
        if share > 0.6:
            add(
                Suggestion(
                    key="model_concentration",
                    title="Проверить, нужна ли дорогая модель всем ролям",
                    why=f"«{top.key}» — ${_money(top.cost_usd)} из ${_money(snapshot.total_cost_usd)} "
                    f"({share * 100:.0f}% расхода).",
                    action="Оставить дорогую модель для важных задач, рутинные роли перевести на дешёвую "
                    "и сравнить качество на недельной выборке.",
                    priority=58,
                )
            )

    # 6. Отмены.
    if snapshot.terminal_count >= 5 and snapshot.cancellation_rate > 0.3:
        add(
            Suggestion(
                key="cancellations",
                title="Сократить отмены: меньше автоматического spawn",
                why=f"Отменено {snapshot.cancelled_count} из {snapshot.terminal_count} "
                f"({_percent(snapshot.cancellation_rate, 1):.0f}%).",
                action="Проверить, какие ветки создаются автоматически, и требовать подтверждения владельца "
                "для дорогих/необратимых шагов; причины отмены сделать обязательным шаблоном.",
                priority=76,
            )
        )

    # 7. Повторяемость одной и той же причины.
    if lines and lines[0].count >= 3:
        add(
            Suggestion(
                key="repeat_reason",
                title="Устранить самую повторяющуюся причину, а не каждый случай",
                why=f"«{lines[0].label}» повторилась {lines[0].count} раз(а) за неделю.",
                action="Завести одну задачу на корень причины (конфиг/промпт/мост/ключ), а не на каждый "
                "инцидент; после исправления сравнить следующую неделю с этой.",
                priority=72,
            )
        )

    # 8. Базовые предложения, чтобы всегда было не меньше трёх.
    if snapshot.failed_count == 0 and snapshot.cancelled_count == 0:
        add(
            Suggestion(
                key="no_failures",
                title="Зафиксировать неделю без провалов как эталон",
                why="За окно нет failed/cancelled — полезно сохранить условия, при которых это получилось.",
                action="Записать модели, роли, лимиты и профили недели; сравнить с ними следующую неделю.",
                priority=20,
            )
        )
    add(
        Suggestion(
            key="keep_cadence",
            title="Оставить self-review в недельном расписании",
            why="Отчёт появляется автоматически и хранится артефактом; без запуска причины и расход снова станут невидимыми.",
            action="Проверить таймер `swarmdeck-selfreview.timer` и наличие отчёта в артефактах раз в неделю.",
            priority=12,
        )
    )
    add(
        Suggestion(
            key="compare_week",
            title="Сравнивать неделю к неделе",
            why="Абсолютные числа без базы не показывают, стало лучше или хуже.",
            action="Хранить JSON-снимок рядом с markdown и сравнивать failed/cost с прошлым отчётом.",
            priority=10,
        )
    )
    add(
        Suggestion(
            key="data_quality",
            title="Проверить полноту причин и стоимости",
            why=f"Причин без текста: {sum(1 for item in (*snapshot.failed, *snapshot.cancelled) if not item.reason)}; "
            f"вызовов без цены: {snapshot.unknown_cost_calls}.",
            action="Добиться, чтобы у каждой failed-задачи был reason, а у платного вызова — cost_basis; "
            "иначе выводы следующей недели будут неполными.",
            priority=15,
        )
    )

    ordered = sorted(candidates.values(), key=lambda item: (-item.priority, item.key))
    return tuple(ordered[:MAX_SUGGESTIONS])


def ensure_min_suggestions(suggestions: Sequence[Suggestion], snapshot: SelfReviewSnapshot) -> tuple[Suggestion, ...]:
    """Страховка: отчёт всегда содержит 3–5 предложений."""

    result = list(suggestions[:MAX_SUGGESTIONS])
    if len(result) >= MIN_SUGGESTIONS:
        return tuple(result)
    for item in build_suggestions(snapshot):
        if all(existing.key != item.key for existing in result):
            result.append(item)
        if len(result) >= MIN_SUGGESTIONS:
            break
    return tuple(result[:MAX_SUGGESTIONS])


# --------------------------------------------------------------------------------------
# Рендер
# --------------------------------------------------------------------------------------


def _money(value: Decimal) -> str:
    value = _decimal(value)
    if value == ZERO:
        return "0.00"
    if abs(value) < Decimal("0.01"):
        return f"{value:.4f}"
    return f"{value:.2f}"


def _cell(value: str) -> str:
    return " ".join((value or "").split()).replace("|", "\\|")[:MAX_GOAL_PREVIEW]


def _issue_table(items: Sequence[TaskIssue]) -> list[str]:
    lines = [
        "| Роль | Задача | Причина | Стоимость |",
        "|---|---|---|---|",
    ]
    for item in items[:20]:
        lines.append(
            f"| {_cell(item.role)} | `{item.task_id[-8:]}` {_cell(item.goal)} | "
            f"{_cell(item.reason) or '—'} | ${_money(item.cost_usd)} |"
        )
    if len(items) > 20:
        lines.append(f"| … | ещё {len(items) - 20} | | |")
    return lines


def _cost_table(lines: Sequence[CostLine], title: str) -> list[str]:
    if not lines:
        return [f"**{title}:** данных нет.", ""]
    out = [f"**{title}:**", "", "| Ключ | Вызовов | Стоимость |", "|---|---:|---:|"]
    for item in lines:
        out.append(f"| {_cell(item.key)} | {item.calls} | ${_money(item.cost_usd)} |")
    out.append("")
    return out


def render_report(snapshot: SelfReviewSnapshot) -> str:
    """Markdown-отчёт с причинами и 3–5 предложениями."""

    iso = snapshot.generated_at.isocalendar()
    week = f"{iso.year}-W{iso.week:02d}"
    total = snapshot.failed_count + snapshot.cancelled_count
    lines: list[str] = [
        f"# Self-review роя за неделю {week}",
        "",
        f"- Окно: `{snapshot.since.isoformat()}` — `{snapshot.until.isoformat()}` (UTC)",
        f"- Сформирован: `{snapshot.generated_at.isoformat()}`",
        f"- Источник данных: `{snapshot.source}`",
        "",
        "## Сводка",
        "",
        "| Показатель | Значение |",
        "|---|---:|",
        f"| Задач создано | {snapshot.tasks_created} |",
        f"| Завершено успешно | {snapshot.tasks_done} |",
        f"| Failed | {snapshot.failed_count} |",
        f"| Cancelled | {snapshot.cancelled_count} |",
        f"| Доля failed | {_percent(snapshot.failure_rate, 1):.1f}% |",
        f"| Расход за неделю | ${_money(snapshot.total_cost_usd)} |",
        f"| Расход на failed | ${_money(snapshot.failed_cost_usd)} |",
        f"| Расход на cancelled | ${_money(snapshot.cancelled_cost_usd)} |",
        f"| Неизвестная стоимость (pending) | ${_money(snapshot.pending_liability_usd)} |",
        f"| Вызовов без effective_cost | {snapshot.unknown_cost_calls} |",
        "",
    ]

    if snapshot.runs:
        parts = ", ".join(f"{key}: {value}" for key, value in sorted(snapshot.runs.items()))
        lines += [f"**Исходы запусков (`session_runs.finished_at` за окно):** {parts}.", ""]

    lines += ["## Причины", ""]
    reasons = reason_lines(snapshot)
    if not reasons:
        lines += ["Причин для разбора нет: за окно нет failed/cancelled.", ""]
    else:
        lines += [
            "| Причина | Случаев | Стоимость | Пример |",
            "|---|---:|---:|---|",
        ]
        for line in reasons:
            sample = _cell(line.samples[0]) if line.samples else "—"
            lines.append(f"| {_cell(line.label)} | {line.count} | ${_money(line.cost_usd)} | {sample} |")
        lines.append("")

    lines += ["## Failed", ""]
    if snapshot.failed:
        lines += _issue_table(snapshot.failed)
    else:
        lines += ["Failed-задач за окно нет."]
    lines.append("")

    lines += ["## Cancelled", ""]
    if snapshot.cancelled:
        lines += _issue_table(snapshot.cancelled)
    else:
        lines += ["Отменённых задач за окно нет."]
    lines.append("")

    lines += ["## Стоимость", ""]
    lines += _cost_table(snapshot.cost_by_model, "По моделям")
    lines += _cost_table(snapshot.cost_by_role, "По ролям")
    lines += _cost_table(snapshot.cost_by_service, "По сервисам")

    suggestions = ensure_min_suggestions(build_suggestions(snapshot), snapshot)
    lines += ["## Предложения (3–5)", ""]
    for index, item in enumerate(suggestions, start=1):
        lines += [
            f"{index}. **{item.title}**",
            f"   - Почему: {item.why}",
            f"   - Что сделать: {item.action}",
        ]
    lines.append("")

    lines += [
        "## Ограничения отчёта",
        "",
        "- Учитываются только задачи, завершившиеся в окне; незавершённые и потерянные run видны отдельно "
        "в журнале и сюда не попадают.",
        "- Стоимость — `usage_settlements.effective_cost_usd`; unknown-вызовы показаны отдельно и не считаются нулём.",
        "- Причины — свободный текст `tasks.result.reason`, сгруппированный по ключевым словам; "
        "полные тексты остаются в БД.",
        f"- Всего failed/cancelled в выборке: {total}.",
        "",
        "---",
        "Сформировано автоматически: `python -m swarmdeck.selfreview`.",
    ]
    # B6/B7: даже причина/цель задачи не должны вынести секрет в артефакт.
    return redact_text("\n".join(lines) + "\n")[0]


# --------------------------------------------------------------------------------------
# Сохранение
# --------------------------------------------------------------------------------------


async def store_artifact(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    content: bytes,
    owner_id: uuid.UUID,
    created_by: uuid.UUID | None,
    artifact_dir: str,
) -> str | None:
    """Кладёт отчёт в штатное хранилище артефактов. None — если хранилище не настроено."""

    if not artifact_dir:
        return None
    from swarmdeck.services.artifacts import ArtifactStorage, put_artifact
    from swarmdeck.wire.c17_artifacts import ArtifactClassification

    storage = ArtifactStorage(artifact_dir)
    async with sessionmaker() as session:
        artifact = await put_artifact(
            session,
            storage,
            owner_id=owner_id,
            created_by=created_by or owner_id,
            content=content,
            mime_type="text/markdown",
            classification=ArtifactClassification.owner_private,
        )
        await session.commit()
    return artifact.artifact_id


def job_spec_handler(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    owner_id: uuid.UUID,
    artifact_dir: str | None = None,
    days: int = WINDOW_DAYS,
):
    """Фабрика обработчика для встроенного планировщика (см. точку подключения в REPORT.md)."""

    async def weekly_selfreview(job: Any, due: datetime) -> str:  # noqa: ANN001 — JobView
        async with sessionmaker() as session:
            snapshot = await collect_snapshot(session, now=due, days=days)
        report = render_report(snapshot)
        artifact_id = None
        target_dir = artifact_dir or os.environ.get("SWARMDECK_ARTIFACT_DIR", "").strip() or None
        if target_dir:
            artifact_id = await store_artifact(
                sessionmaker,
                content=report.encode("utf-8"),
                owner_id=owner_id,
                created_by=owner_id,
                artifact_dir=target_dir,
            )
        return (
            f"failed {snapshot.failed_count}, cancelled {snapshot.cancelled_count}, "
            f"${_money(snapshot.total_cost_usd)}"
            + (f", artifact {artifact_id}" if artifact_id else "")
        )

    return weekly_selfreview


__all__ = [
    "CostLine",
    "ReasonLine",
    "SelfReviewSnapshot",
    "Suggestion",
    "TaskIssue",
    "build_suggestions",
    "classify_reason",
    "collect_snapshot",
    "ensure_min_suggestions",
    "job_spec_handler",
    "reason_lines",
    "render_report",
    "snapshot_from_mapping",
    "snapshot_to_mapping",
    "store_artifact",
]