from __future__ import annotations

import asyncio
import re
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from swarmdeck.core.models.budget import BudgetReservation
from swarmdeck.core.models.core import OperationAttempt
from swarmdeck.core.models.usage import UsageEventRow, UsageSettlement
from swarmdeck.services import budget, usage
from swarmdeck.testing.factories import make_attempt, make_operation
from swarmdeck.wire.c06_budget import BudgetScope, ReservationState
from swarmdeck.wire.c07_usage import (
    UsageCostBasis,
    UsageDraft,
    UsageEntryKind,
    UsageKind,
    UsageOutcome,
    UsagePurpose,
    UsageSent,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time

pytestmark = pytest.mark.pg


def _draft(
    operation_id: uuid.UUID,
    at: datetime,
    *,
    cost: str | None,
    outcome: str,
    sent: str = "yes",
    tokens: tuple[int | None, int | None] = (None, None),
    credits: dict | None = None,
    service: str = "synthetic-provider",
    account: str | None = "fixture-account",
    model: str | None = "fixture-model",
    paid: bool | None = True,
    kind: str = "llm_request",
    cost_basis: str | None = None,
    meta: dict | None = None,
) -> UsageDraft:
    return UsageDraft(
        operation_id=str(operation_id),
        task_id=None,
        run_id=None,
        credential_id=None,
        source_id=None,
        service=service,
        account_ref=account,
        model=model,
        agent_role=None,
        purpose="task",
        kind=kind,
        paid=paid,
        outcome=outcome,
        sent=sent,
        tokens_in=tokens[0],
        tokens_out=tokens[1],
        cache_read_tokens=None if tokens == (None, None) else 0,
        cache_write_tokens=None if tokens == (None, None) else 0,
        credits=credits,
        cost_usd=cost,
        cost_basis=cost_basis or ("provider_reported" if cost is not None else "unknown"),
        occurred_at=format_time(at),
        incurred_at=format_time(at) if cost is not None else None,
        source_revision="1",
        price_revision="1",
        meta=meta or {"limitations": []},
    )


async def _attempt(owner_engine, *, kind="llm") -> tuple[uuid.UUID, uuid.UUID]:
    async with owner_engine.begin() as conn:
        operation_id = await make_operation(conn, kind=kind, safety="remote_idempotent")
        attempt_id = await make_attempt(conn, operation_id, source_revision=1, price_revision=1)
    return operation_id, attempt_id


async def _dispatch(sessionmaker, attempt_id, *, bound="0.75", recorded_events):
    async with sessionmaker.begin() as session:
        await budget.reserve_budget(
            session,
            attempt_id,
            upper_bound_usd=Decimal(bound),
            source_revision=1,
            price_revision=1,
        )
    async with sessionmaker.begin() as session:
        await budget.mark_attempt_dispatched(session, attempt_id)


async def test_initial_event_duplicate_and_unknown_to_known_correction(
    owner_engine, sessionmaker, recorded_events
):
    operation_id, attempt_id = await _attempt(owner_engine)
    await _dispatch(sessionmaker, attempt_id, recorded_events=recorded_events)
    at = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)
    initial = _draft(operation_id, at, cost=None, outcome="unknown")
    async with sessionmaker.begin() as session:
        first = await usage.record_attempt_final(
            session, attempt_id, event_key=f"attempt-final:{attempt_id}", usage=initial, at=at
        )
    async with sessionmaker.begin() as session:
        replay = await usage.record_attempt_final(
            session, attempt_id, event_key=f"attempt-final:{attempt_id}", usage=initial, at=at
        )
    assert first.event_id == replay.event_id
    correction = _draft(
        operation_id,
        at,
        cost="0.60",
        outcome="success",
        tokens=(1200, 300),
    )
    async with sessionmaker.begin() as session:
        adjusted = await usage.record_adjustment(
            session,
            attempt_id,
            event_key=f"adjustment:{attempt_id}:2",
            usage=correction,
            at=at,
        )
    assert adjusted.correction_of == first.event_id
    async with sessionmaker.begin() as session:
        aggregate = await usage.get_usage_report(session, range="all", at=at)
        reservation = await session.scalar(
            select(BudgetReservation).where(BudgetReservation.attempt_id == attempt_id)
        )
        attempt = await session.get(OperationAttempt, attempt_id)
        count = await session.scalar(
            select(func.count()).select_from(UsageEventRow).where(UsageEventRow.attempt_id == attempt_id)
        )
    assert aggregate.totals.llm_requests == 1
    assert aggregate.totals.known_cost_usd == "0.6"
    assert aggregate.totals.cost_usd == "0.6"
    assert aggregate.totals.tokens_in == 1200 and aggregate.totals.tokens_out == 300
    assert reservation.state == "settled" and reservation.actual_cost_usd == Decimal("0.60")
    assert attempt.accounting_revision == 2 and count == 2


async def test_partial_usage_replaces_full_unsettled_bound(owner_engine, sessionmaker, recorded_events):
    operation_id, attempt_id = await _attempt(owner_engine)
    await _dispatch(sessionmaker, attempt_id, bound="0.75", recorded_events=recorded_events)
    at = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)
    partial = _draft(operation_id, at, cost="0.20", outcome="unknown", tokens=(10, 5))
    async with sessionmaker.begin() as session:
        await usage.record_attempt_final(
            session, attempt_id, event_key=f"attempt-final:{attempt_id}", usage=partial, at=at
        )
        exposure = await budget.get_budget_exposure(session, "paid_global", at=at)
    # частичный расход неурегулированной попытки не добавляется поверх полной границы и не вычитается из неё
    assert exposure.known_cost_usd == Decimal("0")
    assert exposure.unsettled_bounds_usd == Decimal("0.75")
    assert exposure.total_usd == Decimal("0.75")
    async with sessionmaker.begin() as session:  # и после старения известной части граница остаётся полной
        later = await budget.get_budget_exposure(session, "paid_global", at=at + timedelta(hours=25))
    assert later.unsettled_bounds_usd == Decimal("0.75") and later.total_usd == Decimal("0.75")


async def test_two_credit_units_are_not_summed_and_balance_is_not_expense(
    owner_engine, sessionmaker, recorded_events
):
    for service, unit, amount in (
        ("provider-a", "points", "2"),
        ("provider-b", "credits", "7"),
    ):
        operation_id, attempt_id = await _attempt(owner_engine)
        await _dispatch(sessionmaker, attempt_id, bound="0.75", recorded_events=recorded_events)
        at = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)
        draft = _draft(
            operation_id,
            at,
            cost="0.10",
            outcome="success",
            tokens=(1, 1),
            credits={"amount": amount, "unit": unit},
            service=service,
        )
        async with sessionmaker.begin() as session:
            await usage.record_attempt_final(
                session, attempt_id, event_key=f"attempt-final:{attempt_id}", usage=draft, at=at
            )
    at = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)
    snapshot = _draft(
        uuid.uuid4(),
        at,
        cost="100",
        outcome=None,
        kind="balance_snapshot",
        paid=None,
        cost_basis="provider_reported",
        tokens=(None, None),
        account=None,
        model=None,
    ).model_copy(update={"operation_id": None})
    async with sessionmaker.begin() as session:
        await usage.record_balance_snapshot(
            session, event_key="balance:snapshot:1", usage=snapshot, at=at
        )
        report = await usage.get_usage_report(session, range="all", at=at)
    assert len(report.totals.credits_by_unit) == 2
    assert {(item.service, item.unit) for item in report.totals.credits_by_unit} == {
        ("provider-a", "points"),
        ("provider-b", "credits"),
    }
    assert report.totals.known_cost_usd == "0.2"
    assert report.totals.llm_requests == 2


async def test_concurrent_adjustments_are_monotonic(owner_engine, sessionmaker, recorded_events):
    operation_id, attempt_id = await _attempt(owner_engine)
    await _dispatch(sessionmaker, attempt_id, recorded_events=recorded_events)
    at = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)
    async with sessionmaker.begin() as session:
        initial = await usage.record_attempt_final(
            session,
            attempt_id,
            event_key=f"attempt-final:{attempt_id}",
            usage=_draft(operation_id, at, cost=None, outcome="unknown"),
            at=at,
        )
    gate = asyncio.Barrier(3)

    async def correct(index: int):
        await gate.wait()
        async with sessionmaker.begin() as session:
            return await usage.record_adjustment(
                session,
                attempt_id,
                event_key=f"adjustment:{attempt_id}:{index}",
                usage=_draft(
                    operation_id,
                    at,
                    cost="0.60" if index == 1 else "0.65",
                    outcome="success",
                    tokens=(100, 20),
                ),
                at=at,
            )

    tasks = [asyncio.create_task(correct(1)), asyncio.create_task(correct(2))]
    await gate.wait()
    events = await asyncio.gather(*tasks)
    assert sorted(int(item.accounting_revision) for item in events) == [2, 3]
    async with sessionmaker.begin() as session:
        revisions = list(
            (
                await session.scalars(
                    select(UsageEventRow.accounting_revision)
                    .where(UsageEventRow.attempt_id == attempt_id)
                    .order_by(UsageEventRow.accounting_revision)
                )
            ).all()
        )
    assert revisions == [1, 2, 3]
    assert all(item.correction_of == initial.event_id for item in events)


async def test_secret_meta_rejected_and_runtime_append_only(owner_engine, sessionmaker, engine, recorded_events):
    operation_id, attempt_id = await _attempt(owner_engine)
    await _dispatch(sessionmaker, attempt_id, recorded_events=recorded_events)
    at = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)
    with pytest.raises(SwarmError) as caught:
        async with sessionmaker.begin() as session:
            await usage.record_attempt_final(
                session,
                attempt_id,
                event_key=f"attempt-final:{attempt_id}",
                usage={
                    **_draft(
                        operation_id,
                        at,
                        cost=None,
                        outcome="unknown",
                    ).model_dump(mode="python"),
                    "meta": {"limitations": [], "api_key": "synthetic"},
                },
                at=at,
            )
    assert caught.value.code is ErrorCode.validation_error

    operation_id, attempt_id = await _attempt(owner_engine)
    await _dispatch(sessionmaker, attempt_id, recorded_events=recorded_events)
    async with sessionmaker.begin() as session:
        await usage.record_attempt_final(
            session,
            attempt_id,
            event_key=f"attempt-final:{attempt_id}",
            usage=_draft(operation_id, at, cost="0.1", outcome="success"),
            at=at,
        )
    async with owner_engine.connect() as conn:
        privileges = await conn.execute(
            text(
                "SELECT table_name, "
                "has_table_privilege('swarmdeck_runtime', table_name, 'SELECT'), "
                "has_table_privilege('swarmdeck_runtime', table_name, 'INSERT'), "
                "has_table_privilege('swarmdeck_runtime', table_name, 'UPDATE'), "
                "has_table_privilege('swarmdeck_runtime', table_name, 'DELETE'), "
                "has_table_privilege('swarmdeck_runtime', table_name, 'TRUNCATE') "
                "FROM unnest(ARRAY['usage_events', 'usage_event_keys']) AS table_name"
            )
        )
        grants = list(privileges)
    assert all(row[1:3] == (True, True) and row[3:] == (False, False, False) for row in grants)
    for table in ("usage_events", "usage_event_keys"):
        for statement in (
            f"UPDATE {table} SET event_key = event_key",
            f"DELETE FROM {table}",
            f"TRUNCATE {table}",
        ):
            with pytest.raises(DBAPIError):
                async with engine.begin() as conn:
                    await conn.execute(text(statement))
            with pytest.raises(DBAPIError):
                async with owner_engine.begin() as conn:
                    await conn.execute(text(statement))


async def test_report_cursor_is_bound_to_filters_and_raw_tail(owner_engine, sessionmaker, recorded_events):
    operation_id, attempt_id = await _attempt(owner_engine)
    await _dispatch(sessionmaker, attempt_id, recorded_events=recorded_events)
    at = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)
    async with sessionmaker.begin() as session:
        await usage.record_attempt_final(
            session,
            attempt_id,
            event_key=f"attempt-final:{attempt_id}",
            usage=_draft(operation_id, at, cost="0.1", outcome="success"),
            at=at,
        )
        report = await usage.get_usage_report(session, range="24h", bucket="hour", at=at)
        raw = await usage.get_usage_raw(session, tail=1)
    assert report.totals.llm_requests == 1 and len(report.series) == 1
    assert len(raw) == 1 and raw[0].event_key == f"attempt-final:{attempt_id}"


async def test_known_cost_invalidation_requires_evidence_and_keeps_liability(
    owner_engine, sessionmaker, recorded_events
):
    operation_id, attempt_id = await _attempt(owner_engine)
    await _dispatch(sessionmaker, attempt_id, bound="0.75", recorded_events=recorded_events)
    at = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)
    async with sessionmaker.begin() as session:
        initial = await usage.record_attempt_final(
            session,
            attempt_id,
            event_key=f"attempt-final:{attempt_id}",
            usage=_draft(operation_id, at, cost=None, outcome="unknown"),
            at=at,
        )
    async with sessionmaker.begin() as session:
        known = await usage.record_adjustment(
            session,
            attempt_id,
            event_key=f"adjustment:{attempt_id}:2",
            usage=_draft(operation_id, at, cost="0.60", outcome="success", tokens=(12, 3)),
            at=at,
        )
    unknown_snapshot = _draft(operation_id, at, cost=None, outcome="unknown")
    with pytest.raises(SwarmError) as missing:
        async with sessionmaker.begin() as session:
            await usage.record_adjustment(
                session,
                attempt_id,
                event_key=f"adjustment:{attempt_id}:3",
                usage=unknown_snapshot,
                at=at,
            )
    assert missing.value.code is ErrorCode.state_conflict

    evidence_id = uuid.uuid4()
    async with sessionmaker.begin() as session:
        uncertain = await usage.record_adjustment(
            session,
            attempt_id,
            event_key=f"adjustment:{attempt_id}:3",
            usage=unknown_snapshot,
            invalidation_evidence_id=evidence_id,
            at=at,
        )
        projection = await session.get(UsageSettlement, attempt_id)
        reservation = await session.scalar(
            select(BudgetReservation).where(BudgetReservation.attempt_id == attempt_id)
        )
        as_of = await session.scalar(select(func.clock_timestamp()))
        aggregate = await usage.get_usage_report(session, range="all", at=as_of)
    assert known.accounting_revision == "2" and uncertain.accounting_revision == "3"
    assert uncertain.correction_of == initial.event_id
    assert projection.effective_cost_usd is None
    assert projection.pending_liability_usd == Decimal("0.75")
    assert projection.invalidation_evidence_id == evidence_id
    assert reservation.state == "uncertain" and reservation.actual_cost_usd is None
    assert aggregate.totals.cost_usd is None and aggregate.totals.unknown_cost_count == 1
    assert aggregate.totals.reserved_upper_bound_usd == "0.75"


async def test_sent_no_is_counted_separately(owner_engine, sessionmaker, recorded_events):
    operation_id, attempt_id = await _attempt(owner_engine)
    at = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)
    async with sessionmaker.begin() as session:
        await usage.record_attempt_final(
            session,
            attempt_id,
            event_key=f"attempt-final:{attempt_id}",
            usage=_draft(operation_id, at, cost=None, outcome="error", sent="no"),
            at=at,
        )
        aggregate = await usage.get_usage_report(session, range="all", at=at)
    assert aggregate.totals.llm_requests == 0
    assert aggregate.totals.not_sent_count == 1
    assert aggregate.totals.unknown_cost_count == 0


async def test_usage_dimensions_page_by_200_and_cursor_binds_filters(
    owner_engine, sessionmaker, recorded_events
):
    attempts = []
    async with owner_engine.begin() as conn:
        for index in range(201):
            operation_id = await make_operation(conn, kind="llm", safety="read_only")
            attempt_id = await make_attempt(
                conn,
                operation_id,
                state="dispatched",
                source_revision=1,
                price_revision=1,
            )
            attempts.append((operation_id, attempt_id, index))
    at = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)
    async with sessionmaker.begin() as session:
        for operation_id, attempt_id, index in attempts:
            await usage.record_attempt_final(
                session,
                attempt_id,
                event_key=f"free-final:{attempt_id}",
                usage=_draft(
                    operation_id,
                    at,
                    cost="0",
                    outcome="success",
                    sent="yes",
                    tokens=(1, 1),
                    model=f"fixture-model-{index:03d}",
                    account=f"fixture-account-{index:03d}",
                    paid=False,
                    cost_basis="free_confirmed",
                ),
                at=at,
            )
        first = await usage.get_usage_report(session, range="all", at=at)
        second = await usage.get_usage_report(
            session, range="all", cursor=first.next_cursor, at=at
        )
        with pytest.raises(SwarmError) as stale:
            await usage.get_usage_report(session, range="7d", cursor=first.next_cursor, at=at)
    assert len(first.by_model) == 200 and len(first.by_account) == 200
    assert first.next_cursor is not None
    assert len(second.by_model) == 1 and len(second.by_account) == 1
    assert second.next_cursor is None
    assert stale.value.code is ErrorCode.cursor_expired


async def test_budget_usage_check_literals_match_wire_enums(owner_engine):
    checks: list[tuple[str, str, type[StrEnum]]] = [
        ("budget_policies", "ck_budget_policies_scope", BudgetScope),
        ("budget_reservations", "ck_budget_reservations_state", ReservationState),
        ("usage_events", "ck_usage_events_entry_kind", UsageEntryKind),
        ("usage_events", "ck_usage_events_purpose", UsagePurpose),
        ("usage_events", "ck_usage_events_kind", UsageKind),
        ("usage_events", "ck_usage_events_outcome", UsageOutcome),
        ("usage_events", "ck_usage_events_sent", UsageSent),
        ("usage_events", "ck_usage_events_cost_basis", UsageCostBasis),
    ]
    async with owner_engine.connect() as conn:
        for table, constraint, enum in checks:
            definition = await conn.scalar(
                text(
                    "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c "
                    "JOIN pg_class t ON t.oid = c.conrelid "
                    "WHERE t.relname = :table AND c.conname = :constraint"
                ),
                {"table": table, "constraint": constraint},
            )
            assert definition
            assert set(re.findall(r"'([a-z_]+)'", definition)) == {item.value for item in enum}
