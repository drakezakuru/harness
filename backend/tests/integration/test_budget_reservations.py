from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text

from swarmdeck.core.models.budget import BudgetLock, BudgetReservation
from swarmdeck.core.models.core import OperationAttempt
from swarmdeck.core.models.usage import UsageSettlement
from swarmdeck.services import budget, usage
from swarmdeck.testing.factories import make_attempt, make_operation
from swarmdeck.wire.c06_budget import BudgetScope
from swarmdeck.wire.c07_usage import UsageDraft
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time

pytestmark = pytest.mark.pg


async def _attempt(owner_engine) -> tuple[uuid.UUID, uuid.UUID]:
    async with owner_engine.begin() as conn:
        operation_id = await make_operation(conn, kind="llm", safety="remote_idempotent")
        attempt_id = await make_attempt(conn, operation_id, source_revision=1, price_revision=1)
    return operation_id, attempt_id


def _usage(operation_id: uuid.UUID, at, *, cost: str | None, outcome="success", sent="yes", paid=True):
    return UsageDraft(
        operation_id=str(operation_id),
        task_id=None,
        run_id=None,
        credential_id=None,
        source_id=None,
        service="synthetic-provider",
        account_ref="fixture-account",
        model="fixture-model",
        agent_role=None,
        purpose="task",
        kind="llm_request",
        paid=paid,
        outcome=outcome,
        sent=sent,
        tokens_in=1200 if cost is not None else None,
        tokens_out=300 if cost is not None else None,
        cache_read_tokens=0 if cost is not None else None,
        cache_write_tokens=0 if cost is not None else None,
        credits=None,
        cost_usd=cost,
        cost_basis="provider_reported" if cost is not None else "unknown",
        occurred_at=format_time(at),
        incurred_at=format_time(at) if cost is not None else None,
        source_revision="1",
        price_revision="1",
        meta={"limitations": ["billing_pending"]} if cost is None else {"limitations": []},
    )


async def _settle(sessionmaker, operation_id, attempt_id, *, amount: str, actual: str | None = None, recorded_events):
    async with sessionmaker.begin() as session:
        await budget.reserve_budget(
            session,
            attempt_id,
            upper_bound_usd=Decimal(amount),
            source_revision=1,
            price_revision=1,
        )
    async with sessionmaker.begin() as session:
        await budget.mark_attempt_dispatched(session, attempt_id)
    async with sessionmaker.begin() as session:
        at = await session.scalar(select(func.clock_timestamp()))
        return await usage.record_attempt_final(
            session,
            attempt_id,
            event_key=f"attempt-final:{attempt_id}",
            usage=_usage(operation_id, at, cost=actual or amount),
            at=at,
        )


async def test_seed_unknown_tariff_free_confirmation_and_consumables(owner_engine, sessionmaker, recorded_events):
    async with sessionmaker.begin() as session:
        global_policy = await budget.get_budget_policy(session, BudgetScope.paid_global)
        consumables = await budget.get_budget_policy(session, BudgetScope.consumables)
    assert global_policy.limit == "50" and global_policy.enabled and global_policy.configured
    assert consumables.limit is None and not consumables.configured

    _, unknown_attempt = await _attempt(owner_engine)
    with pytest.raises(SwarmError) as caught:
        async with sessionmaker.begin() as session:
            await budget.reserve_budget(
                session,
                unknown_attempt,
                upper_bound_usd=None,
                source_revision=1,
                price_revision=1,
                price_known=False,
            )
    assert caught.value.code is ErrorCode.budget_unknown
    async with sessionmaker.begin() as session:
        count = await session.scalar(select(func.count()).select_from(BudgetReservation))
        state = await session.scalar(
            select(OperationAttempt.state).where(OperationAttempt.attempt_id == unknown_attempt)
        )
    assert count == 0 and state == "prepared"

    async with sessionmaker.begin() as session:
        assert (
            await budget.reserve_budget(
                session,
                unknown_attempt,
                upper_bound_usd=None,
                source_revision=None,
                price_revision=None,
                paid=False,
                price_known=True,
                free_confirmed=True,
            )
            is None
        )
    async with sessionmaker.begin() as session:
        await budget.mark_attempt_dispatched(
            session, unknown_attempt, paid=False, free_confirmed=True
        )
    async with owner_engine.connect() as conn:
        count = await conn.scalar(text("SELECT count(*) FROM budget_reservations"))
    assert count == 0

    _, consumable_attempt = await _attempt(owner_engine)
    with pytest.raises(SwarmError) as blocked:
        async with sessionmaker.begin() as session:
            await budget.reserve_budget(
                session,
                consumable_attempt,
                upper_bound_usd=Decimal("0.10"),
                source_revision=1,
                price_revision=1,
                scopes=(BudgetScope.consumables,),
            )
    assert blocked.value.code is ErrorCode.budget_unknown


async def test_round_up_and_dispatched_reserve_does_not_expire(owner_engine, sessionmaker, recorded_events):
    _, attempt_id = await _attempt(owner_engine)
    async with sessionmaker.begin() as session:
        at = await session.scalar(select(func.clock_timestamp()))
        reservation = await budget.reserve_budget(
            session,
            attempt_id,
            upper_bound_usd=Decimal("0.0000000000001"),
            source_revision=1,
            price_revision=1,
            at=at,
        )
        assert reservation is not None and reservation.upper_bound_usd == "0.000000000001"
    async with sessionmaker.begin() as session:
        await budget.mark_attempt_dispatched(session, attempt_id)
    async with sessionmaker.begin() as session:
        exposure = await budget.get_budget_exposure(
            session, BudgetScope.paid_global, at=at + timedelta(days=30)
        )
        state = await session.scalar(
            select(BudgetReservation.state).where(BudgetReservation.attempt_id == attempt_id)
        )
    assert exposure.unsettled_bounds_usd == Decimal("0.000000000001")
    assert state == "dispatched"


async def test_actual_replaces_bound_and_policy_reduction_keeps_facts(
    owner_engine, sessionmaker, recorded_events
):
    operation_id, attempt_id = await _attempt(owner_engine)
    await _settle(sessionmaker, operation_id, attempt_id, amount="0.75", actual="0.60", recorded_events=recorded_events)
    async with sessionmaker.begin() as session:
        exposure = await budget.get_budget_exposure(session, BudgetScope.paid_global)
    assert exposure.known_cost_usd == Decimal("0.60")
    assert exposure.unsettled_bounds_usd == 0

    async with sessionmaker.begin() as session:
        await budget.edit_budget_policy(
            session,
            BudgetScope.paid_global,
            limit_usd=Decimal("0.50"),
            window_seconds=86400,
            enabled=True,
            configured=True,
        )
    _, next_attempt = await _attempt(owner_engine)
    with pytest.raises(SwarmError) as blocked:
        async with sessionmaker.begin() as session:
            await budget.reserve_budget(
                session,
                next_attempt,
                upper_bound_usd=Decimal("0.01"),
                source_revision=1,
                price_revision=1,
            )
    assert blocked.value.code is ErrorCode.budget_exceeded
    async with sessionmaker.begin() as session:
        row = await session.scalar(
            select(UsageSettlement).where(UsageSettlement.attempt_id == attempt_id)
        )
        exposure = await budget.get_budget_exposure(session, BudgetScope.paid_global)
    assert row.effective_cost_usd == Decimal("0.60")
    assert exposure.known_cost_usd == Decimal("0.60")


async def test_concurrent_admission_known_49_allows_one_bound(owner_engine, sessionmaker, recorded_events):
    operation_id, known_attempt = await _attempt(owner_engine)
    await _settle(sessionmaker, operation_id, known_attempt, amount="49", recorded_events=recorded_events)
    _, left = await _attempt(owner_engine)
    _, right = await _attempt(owner_engine)
    gate = asyncio.Barrier(3)

    async def reserve_one(attempt_id):
        await gate.wait()
        try:
            async with sessionmaker.begin() as session:
                await budget.reserve_budget(
                    session,
                    attempt_id,
                    upper_bound_usd=Decimal("0.75"),
                    source_revision=1,
                    price_revision=1,
                )
            return "accepted"
        except SwarmError as exc:
            return exc.code

    tasks = [asyncio.create_task(reserve_one(left)), asyncio.create_task(reserve_one(right))]
    await gate.wait()
    results = await asyncio.gather(*tasks)
    assert results.count("accepted") == 1
    assert results.count(ErrorCode.budget_exceeded) == 1


async def test_over_bound_actual_blocks_until_reconciliation_even_if_global_disabled(
    owner_engine, sessionmaker, recorded_events
):
    async with sessionmaker.begin() as session:
        await budget.edit_budget_policy(
            session,
            BudgetScope.paid_global,
            limit_usd=Decimal("50"),
            window_seconds=86400,
            enabled=False,
            configured=True,
        )
    operation_id, attempt_id = await _attempt(owner_engine)
    await _settle(
        sessionmaker,
        operation_id,
        attempt_id,
        amount="0.50",
        actual="0.75",
        recorded_events=recorded_events,
    )
    async with sessionmaker.begin() as session:
        row = await session.scalar(
            select(BudgetReservation).where(BudgetReservation.attempt_id == attempt_id)
        )
        lock = await session.get(BudgetLock, BudgetScope.paid_global.value)
    assert row.actual_cost_usd == Decimal("0.75") and row.state == "settled"
    assert lock.blocked is True

    _, blocked_attempt = await _attempt(owner_engine)
    with pytest.raises(SwarmError) as blocked:
        async with sessionmaker.begin() as session:
            await budget.reserve_budget(
                session,
                blocked_attempt,
                upper_bound_usd=Decimal("0.01"),
                source_revision=1,
                price_revision=1,
            )
    assert blocked.value.code is ErrorCode.budget_exceeded

    async with sessionmaker.begin() as session:
        await budget.reconcile_budget_anomaly(
            session, (BudgetScope.paid_global,), evidence_id=uuid.uuid4()
        )
    _, next_attempt = await _attempt(owner_engine)
    async with sessionmaker.begin() as session:
        reservation = await budget.reserve_budget(
            session,
            next_attempt,
            upper_bound_usd=Decimal("0.01"),
            source_revision=1,
            price_revision=1,
        )
    assert reservation is not None
    types = {event.event_type for event in recorded_events}
    assert {"budget.reserved", "budget.settled", "budget.anomaly", "budget.reconciled"} <= types
