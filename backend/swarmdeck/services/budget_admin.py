"""Бюджет для владельца: обзор, настройка лимитов, ручная сверка неопределённых вызовов, снятие блокировки.

Без этого слоя после обрыва связи или ответа провайдера без `usage` резерв оставался «неопределённым» навсегда и бессрочно ел
окно лимита (границу держит любая неурегулированная попытка независимо от возраста), а после расхода выше оценки платные
вызовы блокировались без способа снять блокировку. Здесь владелец сообщает фактическую стоимость по данным провайдера; сервер не
выдумывает её сам и не повторяет платный вызов (→ п. B29, B30).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.artifacts import ArtifactRow
from swarmdeck.core.models.budget import BudgetLock, BudgetReservation
from swarmdeck.core.models.core import ExternalOperation, OperationAttempt
from swarmdeck.core.models.findings import EvidenceRow
from swarmdeck.core.models.usage import UsageSettlement
from swarmdeck.services import budget, paid_calls, usage
from swarmdeck.wire.c06_budget import BudgetPolicy, BudgetScope
from swarmdeck.wire.c07_usage import UsageCostBasis, UsageEvent, UsageOutcome, UsageSent
from swarmdeck.wire.c10_findings import EvidenceProducer, ObservationStatus, SourceKind
from swarmdeck.wire.enums import OperationState
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError
from swarmdeck.wire.types import decimal_to_money, format_time, money_to_decimal

OWNER_SETTLED = "owner_reconciled"
_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck:budget:owner-settle")
MAX_UNCERTAIN = 100


@dataclass(frozen=True)
class ScopeView:
    policy: BudgetPolicy
    known_cost_usd: Decimal
    unsettled_bounds_usd: Decimal
    held_bounds_usd: Decimal
    blocked: bool

    @property
    def total_usd(self) -> Decimal:
        return self.known_cost_usd + self.unsettled_bounds_usd + self.held_bounds_usd

    @property
    def remaining_usd(self) -> Decimal | None:
        if not self.policy.enabled or self.policy.limit is None:
            return None
        return max(money_to_decimal(self.policy.limit) - self.total_usd, Decimal(0))


@dataclass(frozen=True)
class UncertainCall:
    operation_id: str
    attempt_id: str
    operation_state: str
    reservation_state: str
    upper_bound_usd: str
    model: str | None
    occurred_at: str | None
    reason: str | None


@dataclass(frozen=True)
class Overview:
    scopes: list[ScopeView]
    uncertain: list[UncertainCall]


def _cost(value: Decimal | str) -> Decimal:
    """Стоимость от владельца: неотрицательное десятичное в границах контракта Money."""
    try:
        number = value if isinstance(value, Decimal) else money_to_decimal(value)
        if not number.is_finite() or number < 0:
            raise ValueError("negative")
        return money_to_decimal(decimal_to_money(number))
    except (ArithmeticError, ValueError):
        raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="actual_cost_usd", code="money")]) from None


async def overview(session: AsyncSession) -> Overview:
    views: list[ScopeView] = []
    for scope in BudgetScope:
        policy = await budget.get_budget_policy(session, scope)
        exposure = await budget.get_budget_exposure(session, scope)
        lock = await session.get(BudgetLock, scope.value)
        views.append(
            ScopeView(
                policy=policy, known_cost_usd=exposure.known_cost_usd, unsettled_bounds_usd=exposure.unsettled_bounds_usd,
                held_bounds_usd=exposure.held_bounds_usd, blocked=bool(lock and lock.blocked),
            )
        )
    rows = (
        await session.execute(
            select(BudgetReservation, OperationAttempt, ExternalOperation, UsageSettlement)
            .join(OperationAttempt, OperationAttempt.attempt_id == BudgetReservation.attempt_id)
            .join(ExternalOperation, ExternalOperation.operation_id == OperationAttempt.operation_id)
            .outerjoin(UsageSettlement, UsageSettlement.attempt_id == BudgetReservation.attempt_id)
            .where(BudgetReservation.state == "uncertain")
            .order_by(BudgetReservation.created_at.desc())
            .limit(MAX_UNCERTAIN)
        )
    ).all()
    uncertain = [
        UncertainCall(
            operation_id=str(op.operation_id), attempt_id=str(attempt.attempt_id), operation_state=op.state,
            reservation_state=reservation.state, upper_bound_usd=decimal_to_money(reservation.upper_bound_usd),
            model=settlement.model if settlement else None,
            occurred_at=format_time(settlement.occurred_at) if settlement else None, reason=op.unknown_reason,
        )
        for reservation, attempt, op, settlement in rows
    ]
    return Overview(scopes=views, uncertain=uncertain)


async def set_policy(
    session: AsyncSession, scope: BudgetScope | str, *, expected_revision: int, limit_usd: Decimal | str | None, enabled: bool
) -> BudgetPolicy:
    """Лимит и включённость; окно остаётся прежним (скользящие 24 часа — решение владельца). `limit_usd=None` — лимит не задан."""
    current = await budget.get_budget_policy(session, scope)
    limit = None if limit_usd is None else _cost(limit_usd)
    return await budget.edit_budget_policy(
        session, scope, limit_usd=limit, window_seconds=int(current.window_seconds), enabled=enabled,
        configured=limit is not None, expected_revision=expected_revision,
    )


def parse_cost(value: Decimal | str) -> Decimal:
    return _cost(value)


async def can_settle(session: AsyncSession, operation_id: uuid.UUID) -> bool:
    """Предпроверка без блокировок: у последней попытки есть неопределённый резерв. Нужна, чтобы не писать файл-доказательство
    для заявления, которое всё равно будет отклонено (окончательное решение принимает `settle_uncertain` под блокировками)."""
    attempt_id = await _latest_attempt_id(session, operation_id)
    if attempt_id is None:
        return False
    state = await session.scalar(select(BudgetReservation.state).where(BudgetReservation.attempt_id == attempt_id))
    return state == "uncertain"


async def _owner_evidence(session: AsyncSession, operation_id: uuid.UUID, artifact_id: uuid.UUID) -> uuid.UUID:
    artifact = await session.get(ArtifactRow, artifact_id)
    if artifact is None or artifact.state != "available":
        raise SwarmError(ErrorCode.not_found)
    row = EvidenceRow(
        evidence_id=uuid.uuid4(), operation_id=operation_id, artifact_id=artifact.artifact_id, producer=EvidenceProducer.owner.value,
        url=None, source_kind=SourceKind.unknown.value, observation_status=ObservationStatus.available.value,
        observed_at=datetime.now(UTC), content_digest=artifact.content_digest, classification=artifact.classification,
    )
    session.add(row)
    await session.flush()
    return row.evidence_id


async def settle_uncertain(
    session: AsyncSession, operation_id: uuid.UUID, *, actual_cost_usd: Decimal | str, evidence_artifact_id: uuid.UUID | None = None
) -> UsageEvent:
    """Владелец сообщает фактическую стоимость вызова по данным провайдера (0 — «не списали»); неопределённый резерв закрывается
    поправкой учёта. Вызов с неизвестным исходом при этом получает исход по заявлению владельца (деньги списаны — успех, нет — отказ);
    у вызова с известным исходом (успех без `usage`, ошибка провайдера после отправки) исход не меняется — сверяется только стоимость."""
    cost = _cost(actual_cost_usd)
    attempt_id = await _latest_attempt_id(session, operation_id)
    if attempt_id is None:
        raise SwarmError(ErrorCode.not_found if await session.get(ExternalOperation, operation_id) is None else ErrorCode.state_conflict)
    await budget.lock_scopes_for_attempt(session, attempt_id)  # порядок C0: scopes → операция → попытка → резерв (как у шлюза и retry)
    operation = await session.get(ExternalOperation, operation_id, with_for_update=True, populate_existing=True)
    attempt = await session.get(OperationAttempt, attempt_id, with_for_update=True, populate_existing=True)
    if operation is None or attempt is None:
        raise SwarmError(ErrorCode.not_found)
    if await _latest_attempt_id(session, operation_id) != attempt_id:
        raise SwarmError(ErrorCode.state_conflict)  # пока ждали блокировки, появилась новая попытка: сверка идёт по ней отдельно
    event_key = f"owner-settle:{attempt_id}"  # у каждой попытки своя сверка: повтор операции не подменяет её событием прежней
    done = await usage.get_event_by_key(session, event_key)
    if done is not None:  # то же заявление повторено: прежний результат; другая сумма — конфликт, а не молчаливая перезапись
        if done.cost_usd is not None and money_to_decimal(done.cost_usd) == cost:
            return done
        raise SwarmError(ErrorCode.idempotency_conflict)
    reservation = await session.scalar(select(BudgetReservation).where(BudgetReservation.attempt_id == attempt_id).with_for_update())
    if reservation is None or reservation.state != "uncertain":
        raise SwarmError(ErrorCode.state_conflict)
    evidence_id = (
        uuid.uuid5(_NAMESPACE, event_key) if evidence_artifact_id is None
        else await _owner_evidence(session, operation_id, evidence_artifact_id)  # заявление владельца — файл-доказательство, а не только строка
    )
    initial = await usage.initial_draft(session, attempt_id)
    limitations = [*initial.meta.limitations, *([] if OWNER_SETTLED in initial.meta.limitations else [OWNER_SETTLED])]
    changes = {
        "cost_usd": decimal_to_money(cost), "cost_basis": UsageCostBasis.provider_reported,
        "incurred_at": initial.occurred_at, "meta": initial.meta.model_copy(update={"limitations": limitations}),
    }
    if operation.state == OperationState.unknown.value:
        outcome = UsageOutcome.success if cost > 0 else UsageOutcome.error
        draft = initial.model_copy(update={**changes, "outcome": outcome, "sent": UsageSent.yes})
        settlement = await paid_calls.reconcile_unknown(
            session, operation_id, outcome=OperationState.succeeded if cost > 0 else OperationState.failed,
            evidence_id=evidence_id, usage=draft, event_key=event_key,
        )
        return settlement.event
    if operation.state in (OperationState.succeeded.value, OperationState.failed.value):
        draft = initial.model_copy(update={**changes, "sent": UsageSent.yes})
        return await usage.record_adjustment(session, attempt_id, event_key=event_key, usage=draft)
    raise SwarmError(ErrorCode.state_conflict)


async def _latest_attempt_id(session: AsyncSession, operation_id: uuid.UUID) -> uuid.UUID | None:
    return await session.scalar(
        select(OperationAttempt.attempt_id).where(OperationAttempt.operation_id == operation_id)
        .order_by(OperationAttempt.attempt_no.desc()).limit(1)
    )


async def unblock(session: AsyncSession, scopes: list[BudgetScope | str]) -> None:
    """Снять блокировку после расхода выше оценки: только когда неопределённых вызовов в области не осталось (сначала сверка)."""
    await budget.reconcile_budget_anomaly(session, scopes, evidence_id=uuid.uuid4())
