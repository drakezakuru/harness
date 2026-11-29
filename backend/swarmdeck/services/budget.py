"""C06 admission, reservation transitions, and rolling budget exposure."""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards.base import GuardViolation
from dontdo.guards.budget import (
    assert_paid_dispatch,
    assert_price_known,
    assert_reservation_transition,
)
from dontdo.guards.operations import require_unsent_proof
from swarmdeck.core.models.budget import (
    BudgetLock,
    BudgetPolicyRow,
    BudgetReservation,
    ReservationScope,
)
from swarmdeck.core.models.core import ExternalOperation, OperationAttempt
from swarmdeck.core.models.usage import UsageSettlement
from swarmdeck.services import events, roy_economy
from swarmdeck.wire.c06_budget import (
    BudgetPolicy,
    BudgetScope,
    Reservation,
    ReservationScopeRef,
    ReservationState,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard
from swarmdeck.wire.types import (
    COUNT_MAX,
    INT64_MAX,
    decimal_to_money,
    format_time,
    int_to_rev,
    money_to_decimal,
    rev_to_int,
)


@dataclass(frozen=True)
class BudgetExposure:
    known_cost_usd: Decimal
    unsettled_bounds_usd: Decimal
    held_bounds_usd: Decimal

    @property
    def total_usd(self) -> Decimal:
        return self.known_cost_usd + self.unsettled_bounds_usd + self.held_bounds_usd


def _guard(callable_, *args, **kwargs) -> None:
    try:
        callable_(*args, **kwargs)
    except GuardViolation as exc:
        raise error_from_guard(exc) from exc


def _invalid() -> SwarmError:
    return SwarmError(ErrorCode.validation_error)


def _as_decimal(value: Decimal | str, *, round_up: bool = False) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, str)):
        raise _invalid()
    try:
        number = value if isinstance(value, Decimal) else money_to_decimal(value)
        return money_to_decimal(decimal_to_money(number, round_up=round_up))
    except (InvalidOperation, ValueError) as exc:
        raise _invalid() from exc


def _revision(value: int | str | None) -> int:
    if isinstance(value, bool) or value is None:
        raise SwarmError(ErrorCode.budget_unknown)
    if isinstance(value, int):
        if value < 0 or value > INT64_MAX:
            raise _invalid()
        return value
    try:
        return rev_to_int(value)
    except ValueError as exc:
        raise _invalid() from exc


def _scopes(
    values: Iterable[BudgetScope | str], *, include_paid_global: bool = True
) -> tuple[str, ...]:
    try:
        scopes = {BudgetScope(value).value for value in values}
    except (TypeError, ValueError) as exc:
        raise _invalid() from exc
    if include_paid_global:
        scopes.add(BudgetScope.paid_global.value)
    return tuple(sorted(scopes))


async def _clock(session: AsyncSession, at: datetime | None = None) -> datetime:
    if at is not None:
        if at.tzinfo is None or at.utcoffset() is None:
            raise _invalid()
        return at
    return await session.scalar(select(func.clock_timestamp()))


async def _lock_scopes(session: AsyncSession, scopes: Iterable[str]) -> dict[str, BudgetLock]:
    names = tuple(sorted(set(scopes)))
    if not names:
        return {}
    rows = (
        await session.scalars(
            select(BudgetLock)
            .where(BudgetLock.scope.in_(names))
            .order_by(BudgetLock.scope)
            .with_for_update()
        )
    ).all()
    result = {row.scope: row for row in rows}
    if set(result) != set(names):
        raise SwarmError(ErrorCode.budget_unknown)
    return result


async def lock_scopes_for_attempt(session: AsyncSession, attempt_id: uuid.UUID) -> dict[str, BudgetLock]:
    """Первый шаг транзакции, которая тронет и операцию, и резерв: scopes (лексикографически),
    затем операция → попытка → резерв (общий порядок Wire C0; иначе возможна взаимоблокировка)."""
    reservation_id = await session.scalar(
        select(OperationAttempt.reservation_id).where(OperationAttempt.attempt_id == attempt_id)
    )
    if reservation_id is None:
        return {}
    names = tuple(
        (
            await session.scalars(
                select(ReservationScope.scope)
                .where(ReservationScope.reservation_id == reservation_id)
                .order_by(ReservationScope.scope)
            )
        ).all()
    )
    return await _lock_scopes(session, names)


async def assert_unsent_proven(session: AsyncSession, attempt: OperationAttempt) -> None:
    """Освобождение резерва только при доказанной неотправке (→ B29)."""
    operation = await session.get(ExternalOperation, attempt.operation_id)
    _guard(
        require_unsent_proof,
        operation_state=None if operation is None else operation.state,
        evidence_id=None if operation is None else operation.outcome_evidence_id,
        attempt_state=attempt.state,
        attempt_sent=attempt.sent,
    )


async def _policies(
    session: AsyncSession, scopes: Iterable[str], *, for_update: bool = False
) -> dict[str, BudgetPolicyRow]:
    statement = (
        select(BudgetPolicyRow)
        .where(BudgetPolicyRow.scope.in_(tuple(sorted(set(scopes)))))
        .order_by(BudgetPolicyRow.scope)
    )
    if for_update:
        statement = statement.with_for_update()
    rows = (await session.scalars(statement)).all()
    result = {row.scope: row for row in rows}
    if len(result) != len(set(scopes)):
        raise SwarmError(ErrorCode.budget_unknown)
    return result


def _policy_dto(row: BudgetPolicyRow) -> BudgetPolicy:
    return BudgetPolicy(
        scope=BudgetScope(row.scope),
        revision=str(row.revision),
        currency="USD",
        limit=decimal_to_money(row.limit_amount) if row.limit_amount is not None else None,
        window_seconds=row.window_seconds,
        enabled=row.enabled,
        configured=row.configured,
    )


async def get_budget_policy(session: AsyncSession, scope: BudgetScope | str) -> BudgetPolicy:
    try:
        name = BudgetScope(scope).value
    except ValueError as exc:
        raise _invalid() from exc
    row = await session.get(BudgetPolicyRow, name)
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return _policy_dto(row)


async def edit_budget_policy(
    session: AsyncSession,
    scope: BudgetScope | str,
    *,
    limit_usd: Decimal | str | None,
    window_seconds: int,
    enabled: bool,
    configured: bool,
    expected_revision: int | None = None,
) -> BudgetPolicy:
    try:
        name = BudgetScope(scope).value
    except ValueError as exc:
        raise _invalid() from exc
    if (
        isinstance(window_seconds, bool)
        or not isinstance(window_seconds, int)
        or not 1 <= window_seconds <= COUNT_MAX
    ):
        raise _invalid()
    if not isinstance(enabled, bool) or not isinstance(configured, bool):
        raise _invalid()
    if configured:
        if limit_usd is None:
            raise _invalid()
        limit = _as_decimal(limit_usd)
    else:
        if limit_usd is not None:
            raise _invalid()
        limit = None

    _locks = await _lock_scopes(session, (name,))
    rows = await _policies(session, (name,), for_update=True)
    row = rows[name]
    if expected_revision is not None and row.revision != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(row.revision))
    row.revision += 1
    row.limit_amount = limit
    row.window_seconds = window_seconds
    row.enabled = enabled
    row.configured = configured
    row.updated_at = func.clock_timestamp()
    await session.flush()
    return _policy_dto(row)


async def _exposure_for(
    session: AsyncSession, scope: str, window_seconds: int, at: datetime
) -> BudgetExposure:
    cutoff = at - timedelta(seconds=window_seconds)
    known = await session.scalar(
        select(func.coalesce(func.sum(UsageSettlement.effective_cost_usd), 0))
        .select_from(BudgetReservation)
        .join(ReservationScope, ReservationScope.reservation_id == BudgetReservation.reservation_id)
        .join(UsageSettlement, UsageSettlement.attempt_id == BudgetReservation.attempt_id)
        .where(
            ReservationScope.scope == scope,
            BudgetReservation.state == "settled",
            UsageSettlement.paid.is_not(False),
            UsageSettlement.effective_cost_usd.is_not(None),
            UsageSettlement.effective_cost_at > cutoff,
            UsageSettlement.effective_cost_at <= at,
        )
    )
    # неурегулированная попытка держит ПОЛНУЮ границу независимо от частичного usage и возраста:
    # старение известной части не должно уменьшать экспозицию (Wire C06)
    unsettled = await session.scalar(
        select(func.coalesce(func.sum(BudgetReservation.upper_bound_usd), 0))
        .select_from(BudgetReservation)
        .join(ReservationScope, ReservationScope.reservation_id == BudgetReservation.reservation_id)
        .where(
            ReservationScope.scope == scope,
            BudgetReservation.state.in_(("dispatched", "uncertain")),
        )
    )
    held = await session.scalar(
        select(func.coalesce(func.sum(BudgetReservation.upper_bound_usd), 0))
        .select_from(BudgetReservation)
        .join(ReservationScope, ReservationScope.reservation_id == BudgetReservation.reservation_id)
        .where(ReservationScope.scope == scope, BudgetReservation.state == "held")
    )
    return BudgetExposure(
        known_cost_usd=Decimal(known or 0),
        unsettled_bounds_usd=Decimal(unsettled or 0),
        held_bounds_usd=Decimal(held or 0),
    )


async def get_budget_exposure(
    session: AsyncSession, scope: BudgetScope | str, *, at: datetime | None = None
) -> BudgetExposure:
    try:
        name = BudgetScope(scope).value
    except ValueError as exc:
        raise _invalid() from exc
    policy = await session.get(BudgetPolicyRow, name)
    if policy is None:
        raise SwarmError(ErrorCode.not_found)
    return await _exposure_for(session, name, policy.window_seconds, await _clock(session, at))


def _reservation_dto(
    row: BudgetReservation, scope_rows: Iterable[ReservationScope]
) -> Reservation:
    scope_refs = [
        ReservationScopeRef(scope=BudgetScope(ref.scope), policy_revision=str(ref.policy_revision))
        for ref in sorted(scope_rows, key=lambda item: item.scope)
    ]
    return Reservation(
        reservation_id=str(row.reservation_id),
        revision=str(row.revision),
        attempt_id=str(row.attempt_id),
        scope_refs=scope_refs,
        upper_bound_usd=decimal_to_money(row.upper_bound_usd),
        source_revision=str(row.source_revision),
        price_revision=str(row.price_revision),
        state=ReservationState(row.state),
        actual_cost_usd=(
            decimal_to_money(row.actual_cost_usd) if row.actual_cost_usd is not None else None
        ),
        settlement_event_id=(str(row.settlement_event_id) if row.settlement_event_id else None),
        created_at=format_time(row.created_at),
        dispatched_at=format_time(row.dispatched_at) if row.dispatched_at is not None else None,
    )


async def _reservation_for_attempt(
    session: AsyncSession, attempt_id: uuid.UUID, *, for_update: bool = False
) -> BudgetReservation | None:
    statement = select(BudgetReservation).where(BudgetReservation.attempt_id == attempt_id)
    if for_update:
        statement = statement.with_for_update()
    return await session.scalar(statement)


async def _reservation_refs(
    session: AsyncSession, reservation_id: uuid.UUID
) -> list[ReservationScope]:
    return list(
        (
            await session.scalars(
                select(ReservationScope)
                .where(ReservationScope.reservation_id == reservation_id)
                .order_by(ReservationScope.scope)
            )
        ).all()
    )


async def reserve_budget(
    session: AsyncSession,
    attempt_id: uuid.UUID,
    *,
    upper_bound_usd: Decimal | str | None,
    source_revision: int | str | None,
    price_revision: int | str | None,
    scopes: Iterable[BudgetScope | str] = (BudgetScope.paid_global,),
    paid: bool = True,
    price_known: bool = True,
    free_confirmed: bool = False,
    at: datetime | None = None,
) -> Reservation | None:
    """Atomically reserve every applicable scope; caller owns the transaction."""
    _guard(assert_price_known, price_known=price_known, free_confirmed=free_confirmed)
    if not paid:
        if not free_confirmed or upper_bound_usd is not None:
            raise SwarmError(ErrorCode.budget_unknown)
        attempt = await session.scalar(
            select(OperationAttempt)
            .where(OperationAttempt.attempt_id == attempt_id)
            .with_for_update()
        )
        if attempt is None:
            raise SwarmError(ErrorCode.not_found)
        if attempt.state != "prepared" or attempt.reservation_id is not None:
            raise SwarmError(ErrorCode.state_conflict)
        return None
    if free_confirmed or upper_bound_usd is None:
        raise SwarmError(ErrorCode.budget_unknown)
    bound = _as_decimal(upper_bound_usd, round_up=True)
    scope_names = _scopes(scopes)
    locks = await _lock_scopes(session, scope_names)
    policies = await _policies(session, scope_names, for_update=True)
    enforce_limits = await roy_economy.cost_limits_enabled(session)
    for name in scope_names:
        if enforce_limits and locks[name].blocked:
            raise SwarmError(ErrorCode.budget_exceeded)
        if enforce_limits and (not policies[name].configured or policies[name].limit_amount is None):
            raise SwarmError(ErrorCode.budget_unknown)

    attempt = await session.scalar(
        select(OperationAttempt).where(OperationAttempt.attempt_id == attempt_id).with_for_update()
    )
    if attempt is None:
        raise SwarmError(ErrorCode.not_found)
    existing = await _reservation_for_attempt(session, attempt_id, for_update=True)
    src_revision = _revision(source_revision if source_revision is not None else attempt.source_revision)
    cost_revision = _revision(price_revision if price_revision is not None else attempt.price_revision)
    if existing is not None:
        refs = await _reservation_refs(session, existing.reservation_id)
        same = (
            existing.upper_bound_usd == bound
            and existing.source_revision == src_revision
            and existing.price_revision == cost_revision
            and tuple(ref.scope for ref in refs) == scope_names
        )
        if not same:
            raise SwarmError(ErrorCode.idempotency_conflict)
        return _reservation_dto(existing, refs)
    if attempt.state != "prepared" or attempt.reservation_id is not None:
        raise SwarmError(ErrorCode.state_conflict)

    when = await _clock(session, at)
    for name in scope_names:
        policy = policies[name]
        exposure = await _exposure_for(session, name, policy.window_seconds, when)
        if enforce_limits and policy.enabled and exposure.total_usd + bound > policy.limit_amount:
            raise SwarmError(ErrorCode.budget_exceeded)

    reservation_id = uuid.uuid4()
    row = BudgetReservation(
        reservation_id=reservation_id,
        attempt_id=attempt_id,
        upper_bound_usd=bound,
        source_revision=src_revision,
        price_revision=cost_revision,
        state=ReservationState.held.value,
        created_at=when,
    )
    session.add(row)
    refs = [
        ReservationScope(
            reservation_id=reservation_id,
            scope=name,
            policy_revision=policies[name].revision,
        )
        for name in scope_names
    ]
    session.add_all(refs)
    attempt.reservation_id = reservation_id
    attempt.source_revision = src_revision  # попытка помнит, по какой версии источника и цены допущена
    attempt.price_revision = cost_revision
    await session.flush()
    await events.emit(
        session,
        events.DomainEvent(
            event_type="budget.reserved",
            entity_type="budget_reservation",
            entity_id=reservation_id,
            entity_revision=row.revision,
            correlation_id=attempt_id,
            payload={
                "attempt_id": str(attempt_id),
                "reservation_id": str(reservation_id),
                "scopes": list(scope_names),
                "upper_bound_usd": decimal_to_money(bound),
            },
        ),
    )
    return _reservation_dto(row, refs)


async def mark_attempt_dispatched(
    session: AsyncSession,
    attempt_id: uuid.UUID,
    *,
    paid: bool = True,
    price_known: bool = True,
    free_confirmed: bool = False,
    at: datetime | None = None,
) -> Reservation | None:
    _guard(assert_price_known, price_known=price_known, free_confirmed=free_confirmed)
    reservation_id = await session.scalar(
        select(OperationAttempt.reservation_id).where(OperationAttempt.attempt_id == attempt_id)
    )
    if reservation_id is None:
        scope_names: tuple[str, ...] = ()
    else:
        scope_names = tuple(
            (
                await session.scalars(
                    select(ReservationScope.scope)
                    .where(ReservationScope.reservation_id == reservation_id)
                    .order_by(ReservationScope.scope)
                )
            ).all()
        )
    locks = await _lock_scopes(session, scope_names)
    policies = await _policies(session, scope_names, for_update=True) if scope_names else {}
    attempt = await session.scalar(
        select(OperationAttempt).where(OperationAttempt.attempt_id == attempt_id).with_for_update()
    )
    if attempt is None:
        raise SwarmError(ErrorCode.not_found)
    reservation = (
        await session.scalar(
            select(BudgetReservation)
            .where(BudgetReservation.reservation_id == reservation_id)
            .with_for_update()
        )
        if reservation_id is not None
        else None
    )
    if attempt.reservation_id != reservation_id or attempt.state != "prepared":
        raise SwarmError(ErrorCode.state_conflict)
    if reservation is not None and await roy_economy.cost_limits_enabled(session):
        for name in scope_names:
            if locks[name].blocked:
                raise SwarmError(ErrorCode.budget_exceeded)
            if not policies[name].configured:
                raise SwarmError(ErrorCode.budget_unknown)
    _guard(
        assert_paid_dispatch,
        paid=paid,
        price_known=price_known,
        free_confirmed=free_confirmed,
        reservation_id=reservation.reservation_id if reservation is not None else None,
        reservation_state=reservation.state if reservation is not None else None,
    )
    when = await _clock(session, at)
    if reservation is not None:
        _guard(assert_reservation_transition, reservation.state, "dispatched", sent="unknown")
        reservation.state = ReservationState.dispatched.value
        reservation.dispatched_at = when
        reservation.revision += 1
    attempt.state = "dispatched"
    attempt.sent = "unknown"
    await session.flush()
    if reservation is None:
        return None
    return _reservation_dto(reservation, await _reservation_refs(session, reservation.reservation_id))


async def reconcile_budget_anomaly(
    session: AsyncSession,
    scopes: Iterable[BudgetScope | str],
    *,
    evidence_id: uuid.UUID,
) -> None:
    if not isinstance(evidence_id, uuid.UUID):
        raise _invalid()
    names = _scopes(scopes, include_paid_global=False)
    if not names:
        raise _invalid()
    locks = await _lock_scopes(session, names)
    active_uncertain = await session.scalar(
        select(func.count())
        .select_from(BudgetReservation)
        .join(ReservationScope, ReservationScope.reservation_id == BudgetReservation.reservation_id)
        .where(
            ReservationScope.scope.in_(names),
            BudgetReservation.state.in_(("dispatched", "uncertain")),
        )
    )
    if active_uncertain:
        raise SwarmError(ErrorCode.state_conflict)
    for row in locks.values():
        row.blocked = False
        row.anomaly_event_id = None
        row.updated_at = func.clock_timestamp()
    await session.flush()
    await events.emit(
        session,
        events.DomainEvent(
            event_type="budget.reconciled",
            entity_type="budget_reconciliation",
            entity_id=evidence_id,
            entity_revision=1,
            correlation_id=evidence_id,
            payload={"evidence_id": str(evidence_id), "scopes": list(names)},
        ),
    )


async def lock_attempt_accounting(
    session: AsyncSession, attempt_id: uuid.UUID
) -> tuple[OperationAttempt, BudgetReservation | None, dict[str, BudgetLock]]:
    probe = await session.execute(
        select(OperationAttempt.attempt_id, OperationAttempt.reservation_id).where(
            OperationAttempt.attempt_id == attempt_id
        )
    )
    row = probe.one_or_none()
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    reservation_id = row.reservation_id
    scope_names: tuple[str, ...] = ()
    if reservation_id is not None:
        scope_names = tuple(
            (
                await session.scalars(
                    select(ReservationScope.scope)
                    .where(ReservationScope.reservation_id == reservation_id)
                    .order_by(ReservationScope.scope)
                )
            ).all()
        )
        if not scope_names:
            raise SwarmError(ErrorCode.state_conflict)
    locks = await _lock_scopes(session, scope_names)
    attempt = await session.scalar(
        select(OperationAttempt).where(OperationAttempt.attempt_id == attempt_id).with_for_update()
    )
    if attempt is None:
        raise SwarmError(ErrorCode.not_found)
    if attempt.reservation_id != reservation_id:
        raise SwarmError(ErrorCode.state_conflict)
    reservation = None
    if attempt.reservation_id is not None:
        reservation = await session.scalar(
            select(BudgetReservation)
            .where(BudgetReservation.reservation_id == attempt.reservation_id)
            .with_for_update()
        )
        if reservation is None:
            raise SwarmError(ErrorCode.state_conflict)
    return attempt, reservation, locks


async def apply_usage_accounting(
    session: AsyncSession,
    attempt: OperationAttempt,
    reservation: BudgetReservation | None,
    locks: dict[str, BudgetLock],
    *,
    usage_event_id: uuid.UUID,
    paid: bool | None,
    sent: str,
    outcome: str | None,
    actual_cost_usd: Decimal | None,
    pending_liability_usd: Decimal,
    invalidation_evidence: bool = False,
    at: datetime | None = None,
) -> None:
    """Update reservation facts and settlement exposure inside the caller's transaction."""
    if actual_cost_usd is not None:
        _as_decimal(actual_cost_usd)
    _as_decimal(pending_liability_usd)
    if reservation is None:
        if sent != "no" and not (paid is False and outcome != "unknown"):
            _guard(
                assert_paid_dispatch,
                paid=paid,
                price_known=actual_cost_usd is not None,
                free_confirmed=paid is False and actual_cost_usd == Decimal(0),
                reservation_id=None,
                reservation_state=None,
            )
        return

    previous = reservation.state
    if sent == "no":
        if previous != ReservationState.held.value:
            raise SwarmError(ErrorCode.state_conflict)  # после dispatch неотправку доказать нельзя
        await assert_unsent_proven(session, attempt)
    complete = outcome != "unknown" and actual_cost_usd is not None
    next_state = previous
    if sent == "no" and previous == ReservationState.held.value:
        next_state = ReservationState.released.value
    elif previous in (ReservationState.dispatched.value, ReservationState.uncertain.value):
        next_state = ReservationState.settled.value if complete else ReservationState.uncertain.value
    elif previous == ReservationState.settled.value:
        if actual_cost_usd is None:
            next_state = ReservationState.uncertain.value
        else:
            next_state = ReservationState.settled.value
    elif previous == ReservationState.held.value:
        raise SwarmError(ErrorCode.state_conflict)
    elif previous == ReservationState.released.value:
        if actual_cost_usd is not None and actual_cost_usd > 0:
            raise SwarmError(ErrorCode.state_conflict)
        return

    if next_state != previous:
        _guard(
            assert_reservation_transition,
            previous,
            next_state,
            sent=sent,
            invalidation_evidence=invalidation_evidence,
        )
    if previous == ReservationState.settled.value and actual_cost_usd is None:
        if not invalidation_evidence:
            raise SwarmError(ErrorCode.state_conflict)
    when = await _clock(session, at)
    reservation.state = next_state
    reservation.actual_cost_usd = actual_cost_usd
    reservation.revision += 1
    if next_state == ReservationState.settled.value:
        reservation.settled_at = when
    elif next_state != ReservationState.released.value:
        reservation.settled_at = None
    if sent == "no" and previous == ReservationState.held.value:
        reservation.actual_cost_usd = None

    if actual_cost_usd is not None and actual_cost_usd > reservation.upper_bound_usd:
        for lock in locks.values():
            lock.blocked = True
            lock.updated_at = when
    await session.flush()

    if next_state == ReservationState.settled.value and actual_cost_usd is not None:
        event_id = await events.emit(
            session,
            events.DomainEvent(
                event_type="budget.settled",
                entity_type="budget_reservation",
                entity_id=reservation.reservation_id,
                entity_revision=reservation.revision,
                correlation_id=attempt.attempt_id,
                payload={
                    "actual_cost_usd": decimal_to_money(actual_cost_usd),
                    "attempt_id": str(attempt.attempt_id),
                    "reservation_id": str(reservation.reservation_id),
                    "usage_event_id": str(usage_event_id),
                },
            ),
        )
        reservation.settlement_event_id = event_id

    if actual_cost_usd is not None and actual_cost_usd > reservation.upper_bound_usd:
        event_id = await events.emit(
            session,
            events.DomainEvent(
                event_type="budget.anomaly",
                entity_type="budget_reservation",
                entity_id=reservation.reservation_id,
                entity_revision=reservation.revision,
                correlation_id=attempt.attempt_id,
                payload={
                    "actual_cost_usd": decimal_to_money(actual_cost_usd),
                    "attempt_id": str(attempt.attempt_id),
                    "reservation_id": str(reservation.reservation_id),
                    "upper_bound_usd": decimal_to_money(reservation.upper_bound_usd),
                },
            ),
        )
        for lock in locks.values():
            lock.anomaly_event_id = event_id
            lock.updated_at = when
    await session.flush()

