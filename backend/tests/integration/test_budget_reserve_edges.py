"""reserve_budget: отказные и идемпотентные ветки — ничего не резервируется, повтор не удваивает резерв."""

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text
from test_budget_reservations import _attempt

from swarmdeck.core.models.budget import BudgetLock, BudgetReservation
from swarmdeck.services import budget, roy_economy
from swarmdeck.wire.c06_budget import BudgetScope
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg


async def reserve(sessionmaker, attempt_id, **over):
    kwargs = {"upper_bound_usd": Decimal("1.00"), "source_revision": 1, "price_revision": 1, **over}
    async with sessionmaker.begin() as session:
        return await budget.reserve_budget(session, attempt_id, **kwargs)


async def refused(sessionmaker, attempt_id, **over):
    with pytest.raises(SwarmError) as info:
        await reserve(sessionmaker, attempt_id, **over)
    return info.value.code


async def reservations(sessionmaker):
    async with sessionmaker.begin() as session:
        return await session.scalar(select(func.count()).select_from(BudgetReservation))


async def test_free_path_needs_confirmation_and_no_bound(owner_engine, sessionmaker, recorded_events):
    _, attempt = await _attempt(owner_engine)
    base = {"paid": False, "source_revision": None, "price_revision": None}
    assert await refused(sessionmaker, attempt, upper_bound_usd=None, free_confirmed=False, **base) == ErrorCode.budget_unknown
    assert await refused(sessionmaker, attempt, upper_bound_usd=Decimal("1"), free_confirmed=True, **base) == ErrorCode.budget_unknown
    assert await reserve(sessionmaker, attempt, upper_bound_usd=None, free_confirmed=True, **base) is None
    assert await reservations(sessionmaker) == 0


async def test_free_path_for_an_unknown_attempt_is_not_found(sessionmaker, recorded_events):
    code = await refused(sessionmaker, uuid.uuid4(), upper_bound_usd=None, paid=False, free_confirmed=True, source_revision=None, price_revision=None)
    assert code == ErrorCode.not_found


async def test_paid_path_refuses_a_missing_bound_or_a_free_confirmation(owner_engine, sessionmaker, recorded_events):
    _, attempt = await _attempt(owner_engine)
    assert await refused(sessionmaker, attempt, upper_bound_usd=None) == ErrorCode.budget_unknown
    assert await refused(sessionmaker, attempt, free_confirmed=True) == ErrorCode.budget_unknown
    assert await reservations(sessionmaker) == 0


@pytest.mark.parametrize("bound", ["-1", "abc", "NaN", 5, True])
async def test_paid_path_refuses_malformed_bounds(owner_engine, sessionmaker, recorded_events, bound):
    _, attempt = await _attempt(owner_engine)
    assert await refused(sessionmaker, attempt, upper_bound_usd=bound) in {ErrorCode.validation_error, ErrorCode.budget_unknown}
    assert await reservations(sessionmaker) == 0


async def test_paid_path_for_an_unknown_attempt_is_not_found(sessionmaker, recorded_events):
    assert await refused(sessionmaker, uuid.uuid4()) == ErrorCode.not_found


async def test_unknown_scope_name_is_invalid(owner_engine, sessionmaker, recorded_events):
    _, attempt = await _attempt(owner_engine)
    assert await refused(sessionmaker, attempt, scopes=("нет_такого",)) == ErrorCode.validation_error


async def test_a_blocked_scope_refuses_every_new_reservation(owner_engine, sessionmaker, recorded_events):
    _, attempt = await _attempt(owner_engine)
    async with sessionmaker.begin() as session:
        lock = await session.get(BudgetLock, BudgetScope.paid_global.value)
        lock.blocked = True
    assert await refused(sessionmaker, attempt) == ErrorCode.budget_exceeded
    assert await reservations(sessionmaker) == 0


async def test_cost_enforcement_off_bypasses_numeric_limit_and_blocked_scope(owner_engine, sessionmaker, recorded_events):
    _, attempt = await _attempt(owner_engine)
    async with sessionmaker.begin() as session:
        await session.execute(text(
            "INSERT INTO roy_feature_flags (screen, enabled) VALUES ('cost_enforcement', false) "
            "ON CONFLICT (screen) DO UPDATE SET enabled = false"
        ))
        lock = await session.get(BudgetLock, BudgetScope.paid_global.value)
        lock.blocked = True
    reservation = await reserve(sessionmaker, attempt, upper_bound_usd=Decimal("50.01"))
    assert reservation is not None and await reservations(sessionmaker) == 1
    async with sessionmaker.begin() as session:
        # Флаг должен снимать и dispatch-проверку blocked/configured, иначе резерв создан, а вызов всё равно отклонён.
        assert await budget.mark_attempt_dispatched(session, attempt, paid=True) is not None


async def test_a_bound_above_the_remaining_limit_is_refused_and_a_bound_at_the_limit_fits(owner_engine, sessionmaker, recorded_events):
    _, attempt = await _attempt(owner_engine)  # лимит paid_global по умолчанию — 50
    assert await refused(sessionmaker, attempt, upper_bound_usd=Decimal("50.01")) == ErrorCode.budget_exceeded
    assert await reservations(sessionmaker) == 0
    reservation = await reserve(sessionmaker, attempt, upper_bound_usd=Decimal("50"))
    assert reservation is not None and await reservations(sessionmaker) == 1


async def test_the_same_request_returns_the_same_reservation_and_a_different_one_conflicts(owner_engine, sessionmaker, recorded_events):
    _, attempt = await _attempt(owner_engine)
    first = await reserve(sessionmaker, attempt, upper_bound_usd=Decimal("2"))
    again = await reserve(sessionmaker, attempt, upper_bound_usd=Decimal("2"))
    assert again.reservation_id == first.reservation_id and await reservations(sessionmaker) == 1
    assert await refused(sessionmaker, attempt, upper_bound_usd=Decimal("3")) == ErrorCode.idempotency_conflict
    assert await refused(sessionmaker, attempt, upper_bound_usd=Decimal("2"), source_revision=9) == ErrorCode.idempotency_conflict
    assert await reservations(sessionmaker) == 1


async def test_a_disabled_policy_does_not_enforce_its_limit_but_still_records_the_reservation(owner_engine, sessionmaker, recorded_events):
    _, attempt = await _attempt(owner_engine)
    async with sessionmaker.begin() as session:
        policy = await budget.get_budget_policy(session, BudgetScope.paid_global)
        await budget.edit_budget_policy(session, BudgetScope.paid_global, limit_usd="1", window_seconds=policy.window_seconds, enabled=False, configured=True)
    reservation = await reserve(sessionmaker, attempt, upper_bound_usd=Decimal("40"))
    assert reservation is not None and await reservations(sessionmaker) == 1


async def test_missing_cost_flag_table_does_not_abort_the_outer_transaction(owner_sessionmaker, sessionmaker):
    async with owner_sessionmaker.begin() as session:
        await session.execute(text("DROP TABLE roy_feature_flags"))
    async with sessionmaker.begin() as session:
        assert await roy_economy.cost_limits_enabled(session) is True
        assert (await session.execute(text("SELECT 1"))).scalar_one() == 1
