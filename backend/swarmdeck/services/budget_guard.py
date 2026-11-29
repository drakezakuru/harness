"""Тир 1 «budget-guard» (архитектура ролей 2026-10-17, ПД-1 «сторожа без LLM», ПД-2 «граница автоматики»).

Механический сторож бюджета, без LLM: подсчёт фактического расхода, сверка с квотами, автостоп при
превышении, еженедельная ведомость окупаемости. Всё, что здесь происходит, — код; формулировка ведомости —
тоже шаблон (ПД-1: модель не нужна).

Источники и границы:
- фактический расход — журнал учёта C07 (`usage_settlements` + `usage_events`): токены по моделям/ролям/роям
  и деньги (`effective_cost_usd`); расходники claim в деньгах — settled-резервы области `consumables`;
- квоты — `budget_policies` (C06): настроенная политика `paid_global` важнее встроенного потолка;
- встроенный суточный потолок $200/24 ч платного расхода — решение владельца 2026-10-16: действует, когда
  политика `paid_global` не настроена или выключена (настроенная и включённая политика его заменяет);
- стоп-флаг — штатный барьер СТОП (C15): `stop.request_stop(reason=autostop_cost)`. Диспетчер задач читает
  его через `system_control.paused` (`orchestrator._closed_gate`, `leases.start_task`, `tasks.create_task`);
  срабатывает сам, без слова владельца (ПД-2); снятие СТОПа — только владельцем;
- **автостоп — под флагом `BUDGET_AUTOSTOP`, по умолчанию ВЫКЛЮЧЕН** (решение владельца 2026-10-17
  «бюджет безлимит», архитектура «Инфраструктурные решения»): учёт, сверка квот, алерты и ведомости
  идут всегда, барьер СТОП ставится только при явно включённом флаге;
- алерты — через почтальона (`services/postman.enqueue`, ПД-1: дедуп по ключу, приоритет alert,
  инцидент обходит тихие часы только при включённом автостопе); число автостопов в ведомости
  считается по фактам — барьерам `stop_barriers`, а не по отправленным алертам.
"""

from __future__ import annotations

import dataclasses
import os
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.budget import BudgetReservation, ReservationScope
from swarmdeck.core.models.claims import ClaimAttempt
from swarmdeck.core.models.core import Task
from swarmdeck.core.models.credentials import CredentialRow
from swarmdeck.core.models.findings import FindingRow
from swarmdeck.core.models.stop import StopBarrier
from swarmdeck.core.models.usage import UsageEventRow, UsageSettlement
from swarmdeck.services import budget, postman, roy_economy, stop, system
from swarmdeck.wire.c06_budget import BudgetScope
from swarmdeck.wire.c15_system import StopReason
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import decimal_to_money, format_time

DAILY_PAID_LIMIT_USD = Decimal("200")  # суточный потолок платного расхода — решение владельца 2026-10-16
DAILY_WINDOW = timedelta(hours=24)
WEEKLY_WINDOW = timedelta(days=7)
GUARD_PERIOD_MINUTES = 15  # период джоба (архитектура ролей, тир 1)
ALERT_STOP_KIND = "budget_stop"
ALERT_WEEKLY_KIND = "budget_weekly"
ALERT_SOURCE = "budget-guard"
ALERT_STOP_DEDUP = timedelta(hours=20)  # не чаще раза в сутки на область (ключ содержит дату)
ALERT_WEEKLY_DEDUP = timedelta(days=6)  # одна ведомость на ISO-неделю
TOP_BREAKDOWN = 10
AUTOSTOP_ENV = "BUDGET_AUTOSTOP"  # "1"/"true"/"yes"/"on" — включает автостоп; по умолчанию выключен


def autostop_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Флаг автостопа (решение владельца 2026-10-17 «бюджет безлимит»): по умолчанию ВЫКЛЮЧЕН —
    сторож считает, алертит и ведёт ведомости, но СТОП не ставит. Включается решением владельца
    (переменная окружения BUDGET_AUTOSTOP=1 у backend-процесса)."""
    env = os.environ if env is None else env
    return env.get(AUTOSTOP_ENV, "").strip().lower() in ("1", "true", "yes", "on")

# ----------------------------------------------------------------------------------------------------------------------
# Вход для сверки и итог сверки (чистые структуры — проверяются без БД)
# ----------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ScopeInput:
    """Снимок одной области квоты: политика и текущая экспозиция (как при допуске, C06)."""

    scope: str
    enabled: bool
    configured: bool
    limit_usd: Decimal | None
    window_seconds: int
    known_usd: Decimal
    unsettled_usd: Decimal
    held_usd: Decimal

    @property
    def total_usd(self) -> Decimal:
        return self.known_usd + self.unsettled_usd + self.held_usd


@dataclass(frozen=True)
class GuardInputs:
    scopes: tuple[ScopeInput, ...]
    daily_paid_known_usd: Decimal  # settled платный расход за последние 24 ч
    daily_limit_usd: Decimal
    cost_limits_enabled: bool = True


@dataclass(frozen=True)
class QuotaBreach:
    scope: str  # 'paid_global' | 'consumables' | 'daily_paid'
    source: str  # 'policy' | 'daily_default'
    limit_usd: Decimal
    total_usd: Decimal
    over_by_usd: Decimal


def evaluate_quotas(inputs: GuardInputs) -> list[QuotaBreach]:
    """Превышение — строго больше лимита (допуск блокирует раньше: `exposure + резерв > лимит`).

    Суточный потолок по умолчанию ($200, решение владельца 2026-10-16) проверяется по settled платному
    расходу за 24 ч и только когда политика `paid_global` не настроена или выключена: настроенная политика
    владельца заменяет встроенное значение (лимиты меняет владелец, → п. A11)."""
    breaches: list[QuotaBreach] = []
    if not inputs.cost_limits_enabled:
        return breaches  # учёт остаётся, числовой автостоп/лимиты выключены
    paid_policy_active = False
    for scope in inputs.scopes:
        active = scope.enabled and scope.configured and scope.limit_usd is not None
        if scope.scope == BudgetScope.paid_global.value and active:
            paid_policy_active = True
        if active and scope.total_usd > scope.limit_usd:
            breaches.append(
                QuotaBreach(
                    scope=scope.scope, source="policy", limit_usd=scope.limit_usd,
                    total_usd=scope.total_usd, over_by_usd=scope.total_usd - scope.limit_usd,
                )
            )
    if not paid_policy_active and inputs.daily_paid_known_usd > inputs.daily_limit_usd:
        breaches.append(
            QuotaBreach(
                scope="daily_paid", source="daily_default", limit_usd=inputs.daily_limit_usd,
                total_usd=inputs.daily_paid_known_usd,
                over_by_usd=inputs.daily_paid_known_usd - inputs.daily_limit_usd,
            )
        )
    return breaches


# ----------------------------------------------------------------------------------------------------------------------
# Подсчёт фактического расхода (журнал учёта C07)
# ----------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Breakdown:
    label: str
    tokens_in: int
    tokens_out: int
    calls: int
    cost_usd: Decimal

    @property
    def tokens_total(self) -> int:
        return self.tokens_in + self.tokens_out


@dataclass(frozen=True)
class UsageTotals:
    since: datetime
    until: datetime
    tokens_in: int
    tokens_out: int
    calls: int
    cost_usd: Decimal
    by_model: tuple[Breakdown, ...]
    by_role: tuple[Breakdown, ...]
    by_swarm: tuple[Breakdown, ...]

    @property
    def tokens_total(self) -> int:
        return self.tokens_in + self.tokens_out


def _preview(text: str, n: int = 80) -> str:
    one = " ".join(text.split())
    return one if len(one) <= n else one[: n - 1] + "…"


async def _clock(session: AsyncSession, at: datetime | None) -> datetime:
    if at is not None:
        if at.tzinfo is None or at.utcoffset() is None:
            raise SwarmError(ErrorCode.validation_error)
        return at
    return await session.scalar(select(func.clock_timestamp()))


async def known_cost_in_scope(
    session: AsyncSession, scope: BudgetScope | str, *, since: datetime, until: datetime
) -> Decimal:
    """Settled платный расход области за произвольное окно (та же выборка, что у экспозиции C06)."""
    try:
        name = BudgetScope(scope).value
    except ValueError as exc:
        raise SwarmError(ErrorCode.validation_error) from exc
    total = await session.scalar(
        select(func.coalesce(func.sum(UsageSettlement.effective_cost_usd), 0))
        .select_from(BudgetReservation)
        .join(ReservationScope, ReservationScope.reservation_id == BudgetReservation.reservation_id)
        .join(UsageSettlement, UsageSettlement.attempt_id == BudgetReservation.attempt_id)
        .where(
            ReservationScope.scope == name,
            BudgetReservation.state == "settled",
            UsageSettlement.paid.is_not(False),
            UsageSettlement.effective_cost_usd.is_not(None),
            UsageSettlement.effective_cost_at > since,
            UsageSettlement.effective_cost_at <= until,
        )
    )
    return Decimal(total or 0)


async def collect_usage(
    session: AsyncSession, *, since: datetime, until: datetime, top: int = TOP_BREAKDOWN
) -> UsageTotals:
    """Токены и деньги из журнала учёта за окно: всего, по моделям, по ролям и по роям (корням задач).

    К попыткам присоединяется только финальная запись события (`attempt_final`): у попытки может быть
    несколько ревизий учёта, и без фильтра settlement засчитывался бы по каждой."""
    token_sum = func.coalesce(UsageSettlement.tokens_in, 0) + func.coalesce(UsageSettlement.tokens_out, 0)
    money_sum = func.coalesce(func.sum(UsageSettlement.effective_cost_usd), 0)

    totals = (
        await session.execute(
            select(
                func.coalesce(func.sum(UsageSettlement.tokens_in), 0).label("tokens_in"),
                func.coalesce(func.sum(UsageSettlement.tokens_out), 0).label("tokens_out"),
                func.count().label("calls"),
                money_sum.label("cost_usd"),
            ).where(UsageSettlement.occurred_at > since, UsageSettlement.occurred_at <= until)
        )
    ).one()

    model_rows = (
        await session.execute(
            select(
                UsageSettlement.model,
                func.coalesce(func.sum(UsageSettlement.tokens_in), 0).label("tokens_in"),
                func.coalesce(func.sum(UsageSettlement.tokens_out), 0).label("tokens_out"),
                func.count().label("calls"),
                money_sum.label("cost_usd"),
            )
            .where(UsageSettlement.occurred_at > since, UsageSettlement.occurred_at <= until)
            .group_by(UsageSettlement.model)
            .order_by(func.sum(token_sum).desc())
            .limit(top)
        )
    ).all()

    # Роль и рой — из задачи события; рой = корень дерева задач (root_id)
    def grouped(column):
        return (
            select(
                column.label("label"),
                func.coalesce(func.sum(UsageSettlement.tokens_in), 0).label("tokens_in"),
                func.coalesce(func.sum(UsageSettlement.tokens_out), 0).label("tokens_out"),
                func.count().label("calls"),
                money_sum.label("cost_usd"),
            )
            .select_from(UsageSettlement)
            .join(
                UsageEventRow,
                (UsageEventRow.attempt_id == UsageSettlement.attempt_id)
                & (UsageEventRow.entry_kind == "attempt_final"),
            )
            .join(Task, Task.id == UsageEventRow.task_id)
            .where(UsageSettlement.occurred_at > since, UsageSettlement.occurred_at <= until)
            .group_by(column)
            .order_by(func.sum(token_sum).desc())
            .limit(top)
        )

    role_rows = (await session.execute(grouped(Task.role))).all()
    swarm_rows = (await session.execute(grouped(Task.root_id))).all()
    goals: dict[uuid.UUID, str] = {}
    if swarm_rows:
        goal_rows = (
            await session.execute(select(Task.id, Task.goal).where(Task.id.in_([row.label for row in swarm_rows])))
        ).all()
        goals = {row.id: row.goal for row in goal_rows}  # цель роя — цель корневой задачи (у корня id == root_id)
    by_swarm = tuple(
        Breakdown(
            label=f"{str(row.label)[:8]} «{_preview(goals.get(row.label, ''))}»",
            tokens_in=int(row.tokens_in), tokens_out=int(row.tokens_out),
            calls=int(row.calls), cost_usd=Decimal(row.cost_usd),
        )
        for row in swarm_rows
    )

    def breakdowns(rows, label_of) -> tuple[Breakdown, ...]:
        return tuple(
            Breakdown(
                label=label_of(row), tokens_in=int(row.tokens_in), tokens_out=int(row.tokens_out),
                calls=int(row.calls), cost_usd=Decimal(row.cost_usd),
            )
            for row in rows
        )

    return UsageTotals(
        since=since, until=until,
        tokens_in=int(totals.tokens_in), tokens_out=int(totals.tokens_out), calls=int(totals.calls),
        cost_usd=Decimal(totals.cost_usd),
        by_model=breakdowns(model_rows, lambda row: row.model or "—"),
        by_role=breakdowns(role_rows, lambda row: row.label),
        by_swarm=by_swarm,
    )


async def collect_inputs(
    session: AsyncSession, *, now: datetime, daily_limit_usd: Decimal = DAILY_PAID_LIMIT_USD
) -> GuardInputs:
    """Политики и экспозиция обеих областей + settled платный расход за 24 ч (окно суточного потолка)."""
    scopes: list[ScopeInput] = []
    for scope in BudgetScope:
        policy = await budget.get_budget_policy(session, scope)
        exposure = await budget.get_budget_exposure(session, scope, at=now)
        scopes.append(
            ScopeInput(
                scope=scope.value, enabled=policy.enabled, configured=policy.configured,
                limit_usd=None if policy.limit is None else Decimal(str(policy.limit)),
                window_seconds=policy.window_seconds,
                known_usd=exposure.known_cost_usd,
                unsettled_usd=exposure.unsettled_bounds_usd, held_usd=exposure.held_bounds_usd,
            )
        )
    daily = await known_cost_in_scope(
        session, BudgetScope.paid_global, since=now - DAILY_WINDOW, until=now
    )
    return GuardInputs(
        scopes=tuple(scopes),
        daily_paid_known_usd=daily,
        daily_limit_usd=daily_limit_usd,
        cost_limits_enabled=await roy_economy.cost_limits_enabled(session),
    )


# ----------------------------------------------------------------------------------------------------------------------
# Прогон сторожа: сверка → стоп + алерт (ПД-2: сам, без слова владельца)
# ----------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class GuardOutcome:
    now: datetime
    inputs: GuardInputs
    breaches: tuple[QuotaBreach, ...]
    stop_active: bool  # система на паузе после прогона (по этой причине или раньше)
    stop_created: bool  # барьер СТОП создан именно этим прогоном
    alerts_created: int


def _breach_text(breach: QuotaBreach, *, autostop: bool) -> str:
    spent, limit = decimal_to_money(breach.total_usd), decimal_to_money(breach.limit_usd)
    if breach.source == "daily_default":
        what = f"платный расход {spent} USD за 24 ч при суточном потолке {limit} USD (решение владельца 2026-10-16)"
    else:
        what = f"расход и резервы {spent} USD при квоте {limit} USD за окно политики"
    if autostop:
        return (
            f"Автостоп по бюджету ({breach.scope}): {what}. "
            "Роевые задачи остановлены (СТОП). Разбор — панель → Бюджет; снимает СТОП только владелец."
        )
    return (
        f"Превышение бюджета ({breach.scope}): {what}. "
        "Автостоп выключен (BUDGET_AUTOSTOP, решение владельца 2026-10-17 «бюджет безлимит») — "
        "задачи продолжаются, учёт идёт. Разбор — панель → Бюджет."
    )


async def run_guard(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    daily_limit_usd: Decimal = DAILY_PAID_LIMIT_USD,
    autostop: bool | None = None,
) -> GuardOutcome:
    """Один прогон (джоб раз в 15 минут): сверка квот; превышение → алерт через почтальона
    (дедуп на сутки), а при включённом `BUDGET_AUTOSTOP` — ещё и СТОП роевых задач.

    Повторный прогон при активном барьере или паузе не создаёт второй барьер; повторный алерт
    того же (область, день) гасится дедупом почтальона. `autostop=None` — читать флаг из окружения."""
    moment = await _clock(session, now)
    if autostop is None:
        autostop = autostop_enabled()
    inputs = await collect_inputs(session, now=moment, daily_limit_usd=daily_limit_usd)
    breaches = evaluate_quotas(inputs)
    stop_active, stop_created, alerts = False, False, 0
    if breaches:
        if autostop:
            try:
                _barrier, stop_created = await stop.request_stop(session, reason=StopReason.autostop_cost)
                stop_active = True
            except SwarmError as exc:
                if exc.code is not ErrorCode.state_conflict:
                    raise
                stop_active = True  # пауза уже стоит (возможно, руками владельца): новый барьер не нужен
        day = moment.date().isoformat()
        for breach in breaches:
            enqueued = await postman.enqueue(
                session,
                source=ALERT_SOURCE,
                priority=postman.Priority.alert,
                text=_breach_text(breach, autostop=autostop),
                dedupe_key=f"{ALERT_STOP_KIND}:{breach.scope}:{day}",
                incident=autostop,  # инцидент — только реальный стоп; «считаем без стопа» тихие часы ждёт
                dedup_window=ALERT_STOP_DEDUP,
            )
            alerts += 1 if enqueued.accepted else 0
    return GuardOutcome(
        now=moment, inputs=inputs, breaches=tuple(breaches),
        stop_active=stop_active, stop_created=stop_created, alerts_created=alerts,
    )


# ----------------------------------------------------------------------------------------------------------------------
# Еженедельная ведомость окупаемости (единый формат: период / что проверено / находки / действия / предложения)
# ----------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class WeeklyData:
    week: str
    since: datetime
    until: datetime
    paid_known_usd: Decimal
    consumables_known_usd: Decimal
    usage: UsageTotals
    findings_new: int
    findings_verified: int
    keys_harvested: int
    claims_succeeded: int
    stops: int  # автостопов по бюджету за период
    proposals: tuple[str, ...]


def propose(data: WeeklyData) -> tuple[str, ...]:
    """Механические предложения владельцу (без LLM): триггер → одна фраза."""
    out: list[str] = []
    spent = data.paid_known_usd + data.consumables_known_usd
    produced = data.findings_verified + data.keys_harvested + data.claims_succeeded
    if spent > 0 and produced == 0:
        out.append("расход есть, подтверждённой добычи нет — проверьте мосты, ключи и постановки ролей")
    if spent == 0 and produced > 0:
        out.append("неделя без платного расхода, добыча идёт — так держать")
    if data.consumables_known_usd > data.paid_known_usd and data.consumables_known_usd > 0:
        out.append("расходники claim дороже моделей — проверьте тарифы капчи/прокси и не берите лишнего")
    if data.usage.tokens_total > 0 and data.usage.by_model:
        top = data.usage.by_model[0]
        share = top.tokens_total / data.usage.tokens_total
        if share > Decimal("0.7") and len(data.usage.by_model) > 1:
            out.append(
                f"модель «{top.label}» съела {share * 100:.0f}% токенов — рассмотрите перебалансировку ролей"
            )
    if data.stops > 0:
        out.append(f"за неделю автостопов: {data.stops} — если это норма, поднимите квоту в панели → Бюджет")
    return tuple(out)


def render_weekly(data: WeeklyData) -> str:
    """Единый формат ведомости: период / что проверено / находки / действия / предложения владельцу."""

    def money(value: Decimal) -> str:
        return f"${decimal_to_money(value)}"

    def lines(items: tuple[Breakdown, ...]) -> str:
        if not items:
            return "—"
        return "; ".join(
            f"{item.label}: {item.tokens_total} ток. ({item.calls} выз., {money(item.cost_usd)})" for item in items
        )

    proposals = "\n".join(f"— {item}" for item in data.proposals) if data.proposals else "— замечаний нет"
    return (
        f"ВЕДОМОСТЬ БЮДЖЕТА — {data.week}\n"
        f"\n"
        f"ПЕРИОД: {format_time(data.since)} — {format_time(data.until)}\n"
        f"ЧТО ПРОВЕРЕНО: журнал учёта (usage), квоты paid_global/consumables и суточный потолок, "
        f"находки, добытые ключи, попытки claim.\n"
        f"НАХОДКИ: потрачено платного {money(data.paid_known_usd)}, из них расходники claim "
        f"{money(data.consumables_known_usd)}; токенов {data.usage.tokens_total} "
        f"(вх {data.usage.tokens_in} / вых {data.usage.tokens_out}, вызовов {data.usage.calls}).\n"
        f"По моделям: {lines(data.usage.by_model)}.\n"
        f"По ролям: {lines(data.usage.by_role)}.\n"
        f"По роям: {lines(data.usage.by_swarm)}.\n"
        f"Добыто: находок {data.findings_new} (подтверждено {data.findings_verified}), "
        f"ключей {data.keys_harvested}, успешных claim {data.claims_succeeded}.\n"
        f"ДЕЙСТВИЯ: автостопов по бюджету за период: {data.stops}.\n"
        f"ПРЕДЛОЖЕНИЯ ВЛАДЕЛЬЦУ:\n{proposals}"
    )


async def weekly_statement(
    session: AsyncSession, *, now: datetime | None = None
) -> dict[str, Any]:
    """Ведомость за скользящие 7 дней; уходит алертом один раз на ISO-неделю (дедуп по ключу недели)."""
    moment = await _clock(session, now)
    iso = moment.isocalendar()
    week = f"{iso.year}-W{iso.week:02d}"
    since, until = moment - WEEKLY_WINDOW, moment
    usage = await collect_usage(session, since=since, until=until)
    paid = await known_cost_in_scope(session, BudgetScope.paid_global, since=since, until=until)
    consumables = await known_cost_in_scope(session, BudgetScope.consumables, since=since, until=until)
    findings_new = int(await session.scalar(
        select(func.count()).select_from(FindingRow).where(FindingRow.created_at > since, FindingRow.created_at <= until)
    ) or 0)
    findings_verified = int(await session.scalar(
        select(func.count()).select_from(FindingRow).where(
            FindingRow.verified_at.is_not(None), FindingRow.verified_at > since, FindingRow.verified_at <= until
        )
    ) or 0)
    keys_harvested = int(await session.scalar(
        select(func.count()).select_from(CredentialRow).where(
            CredentialRow.zone == "harvested", CredentialRow.created_at > since, CredentialRow.created_at <= until
        )
    ) or 0)
    claims_succeeded = int(await session.scalar(
        select(func.count()).select_from(ClaimAttempt).where(
            ClaimAttempt.state == "succeeded", ClaimAttempt.updated_at > since, ClaimAttempt.updated_at <= until
        )
    ) or 0)
    stops = int(await session.scalar(
        select(func.count()).select_from(StopBarrier).where(
            StopBarrier.reason == StopReason.autostop_cost.value,
            StopBarrier.requested_at > since, StopBarrier.requested_at <= until,
        )
    ) or 0)
    data = WeeklyData(
        week=week, since=since, until=until, paid_known_usd=paid, consumables_known_usd=consumables,
        usage=usage, findings_new=findings_new, findings_verified=findings_verified,
        keys_harvested=keys_harvested, claims_succeeded=claims_succeeded, stops=stops, proposals=(),
    )
    data = dataclasses.replace(data, proposals=propose(data))
    text = render_weekly(data)
    enqueued = await postman.enqueue(
        session,
        source=ALERT_SOURCE,
        priority=postman.Priority.digest,
        text=text,
        dedupe_key=f"{ALERT_WEEKLY_KIND}:{week}",
        incident=False,
        dedup_window=ALERT_WEEKLY_DEDUP,
    )
    return {"created": enqueued.accepted, "week": week, "text": text}


# ----------------------------------------------------------------------------------------------------------------------
# Статус для панели (read-only взгляд сторожа: что бы он сделал прямо сейчас)
# ----------------------------------------------------------------------------------------------------------------------


async def guard_status(
    session: AsyncSession, *, now: datetime | None = None, daily_limit_usd: Decimal = DAILY_PAID_LIMIT_USD
) -> dict[str, Any]:
    moment = await _clock(session, now)
    inputs = await collect_inputs(session, now=moment, daily_limit_usd=daily_limit_usd)
    breaches = evaluate_quotas(inputs)
    control = await system.get_system_control(session)
    usage = await collect_usage(session, since=moment - DAILY_WINDOW, until=moment)
    return {
        "now": format_time(moment),
        "paused": control.paused,
        "pause_reason": control.pause_reason,
        "autostop": autostop_enabled(),
        "daily_limit_usd": decimal_to_money(inputs.daily_limit_usd),
        "daily_paid_known_usd": decimal_to_money(inputs.daily_paid_known_usd),
        "scopes": [
            {
                "scope": scope.scope, "enabled": scope.enabled, "configured": scope.configured,
                "limit_usd": None if scope.limit_usd is None else decimal_to_money(scope.limit_usd),
                "window_seconds": scope.window_seconds,
                "known_usd": decimal_to_money(scope.known_usd),
                "unsettled_usd": decimal_to_money(scope.unsettled_usd),
                "held_usd": decimal_to_money(scope.held_usd),
                "total_usd": decimal_to_money(scope.total_usd),
            }
            for scope in inputs.scopes
        ],
        "breaches": [
            {
                "scope": breach.scope, "source": breach.source,
                "limit_usd": decimal_to_money(breach.limit_usd),
                "total_usd": decimal_to_money(breach.total_usd),
                "over_by_usd": decimal_to_money(breach.over_by_usd),
            }
            for breach in breaches
        ],
        "tokens_24h": {
            "tokens_in": usage.tokens_in, "tokens_out": usage.tokens_out, "calls": usage.calls,
            "cost_usd": decimal_to_money(usage.cost_usd),
        },
    }
