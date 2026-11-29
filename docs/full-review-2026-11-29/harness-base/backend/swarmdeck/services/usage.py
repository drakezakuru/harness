"""C07 append-only usage ingestion, absolute corrections, and SQL reports."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationError
from sqlalchemy import and_, case, func, literal, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import assert_no_secrets
from swarmdeck.core.models.core import ExternalOperation, OperationAttempt
from swarmdeck.core.models.usage import UsageEventKey, UsageEventRow, UsageSettlement
from swarmdeck.services import budget
from swarmdeck.wire.c07_usage import (
    CreditsByUnit,
    UsageAccountTotal,
    UsageAggregate,
    UsageBucket,
    UsageCostBasis,
    UsageCoverage,
    UsageDraft,
    UsageEntryKind,
    UsageEvent,
    UsageKind,
    UsageModelTotal,
    UsageOutcome,
    UsageRange,
    UsageResponse,
    UsageSent,
    UsageSeriesPoint,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard, error_from_validation
from swarmdeck.wire.types import (
    decimal_to_money,
    decode_cursor,
    encode_cursor,
    format_time,
    money_to_decimal,
    parse_time,
)

_PAGE_SIZE = 200
_SCHEMA_VERSION = "0.2"
_RANGE_SECONDS = {"1h": 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}


def _guard_secrets(value: Any) -> None:
    try:
        assert_no_secrets(value, rule="B7")
    except GuardViolation as exc:
        raise error_from_guard(exc) from exc


def _draft(value: UsageDraft | Mapping[str, Any], event_key: str) -> UsageDraft:
    raw = value.model_dump(mode="python") if isinstance(value, UsageDraft) else dict(value)
    _guard_secrets(raw)
    _guard_secrets(event_key)
    try:
        return UsageDraft.model_validate(raw)
    except ValidationError as exc:
        raise error_from_validation(exc) from exc


def _hash_payload(
    event_key: str,
    entry_kind: UsageEntryKind,
    attempt_id: uuid.UUID | None,
    correction_of: uuid.UUID | None,
    draft: UsageDraft,
    invalidation_evidence_id: uuid.UUID | None = None,
) -> str:
    payload = {
        "event_key": event_key,
        "entry_kind": entry_kind.value,
        "attempt_id": str(attempt_id) if attempt_id else None,
        "correction_of": str(correction_of) if correction_of else None,
        "invalidation_evidence_id": (
            str(invalidation_evidence_id) if invalidation_evidence_id else None
        ),
        "snapshot": draft.model_dump(mode="json"),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def _uuid(value: str | None) -> uuid.UUID | None:
    return uuid.UUID(value) if value is not None else None


def _event_values(
    event_id: uuid.UUID,
    event_key: str,
    entry_kind: UsageEntryKind,
    revision: int,
    attempt_id: uuid.UUID | None,
    correction_of: uuid.UUID | None,
    draft: UsageDraft,
    observed_at: datetime,
) -> dict[str, Any]:
    return {
        "event_id": event_id,
        "event_key": event_key,
        "schema_version": _SCHEMA_VERSION,
        "entry_kind": entry_kind.value,
        "accounting_revision": revision,
        "correction_of": correction_of,
        "attempt_id": attempt_id,
        "operation_id": _uuid(draft.operation_id),
        "task_id": _uuid(draft.task_id),
        "run_id": _uuid(draft.run_id),
        "credential_id": _uuid(draft.credential_id),
        "source_id": _uuid(draft.source_id),
        "service": draft.service,
        "account_ref": draft.account_ref,
        "model": draft.model,
        "agent_role": draft.agent_role,
        "purpose": draft.purpose.value,
        "kind": draft.kind.value,
        "paid": draft.paid,
        "outcome": draft.outcome.value if draft.outcome is not None else None,
        "sent": draft.sent.value,
        "tokens_in": draft.tokens_in,
        "tokens_out": draft.tokens_out,
        "cache_read_tokens": draft.cache_read_tokens,
        "cache_write_tokens": draft.cache_write_tokens,
        "credits_amount": (
            money_to_decimal(draft.credits.amount) if draft.credits is not None else None
        ),
        "credits_unit": draft.credits.unit if draft.credits is not None else None,
        "cost_usd": money_to_decimal(draft.cost_usd) if draft.cost_usd is not None else None,
        "cost_basis": draft.cost_basis.value,
        "occurred_at": parse_time(draft.occurred_at),
        "incurred_at": parse_time(draft.incurred_at) if draft.incurred_at is not None else None,
        "observed_at": observed_at,
        "source_revision": int(draft.source_revision) if draft.source_revision is not None else None,
        "price_revision": int(draft.price_revision) if draft.price_revision is not None else None,
        "meta": draft.meta.model_dump(mode="json"),
    }


def _event_dto(row: UsageEventRow) -> UsageEvent:
    _guard_secrets(row.meta)
    return UsageEvent(
        event_id=str(row.event_id),
        schema_version=row.schema_version,
        event_key=row.event_key,
        entry_kind=UsageEntryKind(row.entry_kind),
        accounting_revision=str(row.accounting_revision),
        correction_of=str(row.correction_of) if row.correction_of else None,
        attempt_id=str(row.attempt_id) if row.attempt_id else None,
        operation_id=str(row.operation_id) if row.operation_id else None,
        task_id=str(row.task_id) if row.task_id else None,
        run_id=str(row.run_id) if row.run_id else None,
        credential_id=str(row.credential_id) if row.credential_id else None,
        source_id=str(row.source_id) if row.source_id else None,
        service=row.service,
        account_ref=row.account_ref,
        model=row.model,
        agent_role=row.agent_role,
        purpose=row.purpose,
        kind=row.kind,
        paid=row.paid,
        outcome=row.outcome,
        sent=row.sent,
        tokens_in=row.tokens_in,
        tokens_out=row.tokens_out,
        cache_read_tokens=row.cache_read_tokens,
        cache_write_tokens=row.cache_write_tokens,
        credits=(
            {"amount": decimal_to_money(row.credits_amount), "unit": row.credits_unit}
            if row.credits_amount is not None and row.credits_unit is not None
            else None
        ),
        cost_usd=decimal_to_money(row.cost_usd) if row.cost_usd is not None else None,
        cost_basis=row.cost_basis,
        occurred_at=format_time(row.occurred_at),
        incurred_at=format_time(row.incurred_at) if row.incurred_at is not None else None,
        observed_at=format_time(row.observed_at),
        source_revision=str(row.source_revision) if row.source_revision is not None else None,
        price_revision=str(row.price_revision) if row.price_revision is not None else None,
        meta=row.meta,
    )


async def _db_now(session: AsyncSession, at: datetime | None) -> datetime:
    if at is not None:
        if at.tzinfo is None or at.utcoffset() is None:
            raise SwarmError(ErrorCode.validation_error)
        return at
    return await session.scalar(select(func.clock_timestamp()))


async def _duplicate(
    session: AsyncSession, event_key: str, payload_hash: str
) -> UsageEvent | None:
    row = await session.get(UsageEventKey, event_key)
    if row is None:
        return None
    if row.payload_hash != payload_hash:
        raise SwarmError(ErrorCode.idempotency_conflict)
    event = await session.get(UsageEventRow, row.event_id)
    if event is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    return _event_dto(event)


async def _insert_event(
    session: AsyncSession,
    *,
    event_key: str,
    payload_hash: str,
    event_id: uuid.UUID,
    entry_kind: UsageEntryKind,
    revision: int,
    attempt_id: uuid.UUID | None,
    correction_of: uuid.UUID | None,
    draft: UsageDraft,
    observed_at: datetime,
) -> UsageEvent:
    key_table = UsageEventKey.__table__
    result = await session.execute(
        pg_insert(key_table)
        .values(
            event_key=event_key,
            event_id=event_id,
            event_time=parse_time(draft.occurred_at),
            payload_hash=payload_hash,
        )
        .on_conflict_do_nothing(index_elements=[key_table.c.event_key])
        .returning(key_table.c.event_id)
    )
    inserted = result.scalar_one_or_none()
    if inserted is None:
        duplicate = await _duplicate(session, event_key, payload_hash)
        if duplicate is None:
            raise SwarmError(ErrorCode.dependency_unavailable)
        return duplicate
    row = UsageEventRow(
        **_event_values(
            event_id,
            event_key,
            entry_kind,
            revision,
            attempt_id,
            correction_of,
            draft,
            observed_at,
        )
    )
    session.add(row)
    await session.flush()
    return _event_dto(row)


def _check_admission(
    draft: UsageDraft, reservation: Any, attempt: OperationAttempt
) -> None:
    if draft.sent is UsageSent.no:
        return
    if attempt.state not in {"dispatched", "final"}:
        raise SwarmError(ErrorCode.state_conflict)
    if reservation is None:
        if draft.paid is not False or draft.cost_basis is not UsageCostBasis.free_confirmed:
            raise SwarmError(ErrorCode.budget_unknown)
    elif reservation.state not in {"dispatched", "uncertain", "settled"}:
        raise SwarmError(ErrorCode.state_conflict)
    if draft.operation_id is not None and uuid.UUID(draft.operation_id) != attempt.operation_id:
        raise SwarmError(ErrorCode.state_conflict)
    if draft.run_id is not None and attempt.run_id is not None:
        if uuid.UUID(draft.run_id) != attempt.run_id:
            raise SwarmError(ErrorCode.state_conflict)


def _pending_liability(draft: UsageDraft, reservation: Any) -> Decimal:
    if reservation is None or draft.sent is UsageSent.no:
        return Decimal(0)
    bound = reservation.upper_bound_usd
    if draft.cost_usd is None:
        return bound
    actual = money_to_decimal(draft.cost_usd)
    if draft.outcome is UsageOutcome.unknown:
        return max(bound - actual, Decimal(0))
    return Decimal(0)


def _projection_values(
    event: UsageEvent,
    initial_sent: str,
    initial_occurred_at: datetime,
    pending_liability_usd: Decimal,
    invalidation_evidence_id: uuid.UUID | None,
) -> dict[str, Any]:
    credits = event.credits
    return {
        "initial_event_id": uuid.UUID(event.event_id),
        "latest_event_id": uuid.UUID(event.event_id),
        "accounting_revision": int(event.accounting_revision),
        "effective_cost_usd": (
            money_to_decimal(event.cost_usd) if event.cost_usd is not None else None
        ),
        "pending_liability_usd": pending_liability_usd,
        "invalidation_evidence_id": invalidation_evidence_id,
        "service": event.service,
        "source_id": _uuid(event.source_id),
        "credential_id": _uuid(event.credential_id),
        "account_ref": event.account_ref,
        "model": event.model,
        "agent_role": event.agent_role,
        "purpose": event.purpose.value,
        "kind": event.kind.value,
        "paid": event.paid,
        "outcome": event.outcome.value if event.outcome is not None else None,
        "initial_sent": initial_sent,
        "tokens_in": event.tokens_in,
        "tokens_out": event.tokens_out,
        "cache_read_tokens": event.cache_read_tokens,
        "cache_write_tokens": event.cache_write_tokens,
        "credits_amount": money_to_decimal(credits.amount) if credits is not None else None,
        "credits_unit": credits.unit if credits is not None else None,
        "cost_basis": event.cost_basis.value,
        "occurred_at": initial_occurred_at,
        "incurred_at": parse_time(event.incurred_at) if event.incurred_at is not None else None,
        "effective_cost_at": (
            parse_time(event.incurred_at) if event.incurred_at is not None else parse_time(event.observed_at)
        )
        if event.cost_usd is not None
        else None,
        "observed_at": parse_time(event.observed_at),
    }


async def record_attempt_final(
    session: AsyncSession,
    attempt_id: uuid.UUID,
    *,
    event_key: str,
    usage: UsageDraft | Mapping[str, Any],
    at: datetime | None = None,
) -> UsageEvent:
    draft = _draft(usage, event_key)
    attempt, reservation, locks = await budget.lock_attempt_accounting(session, attempt_id)
    when = await _db_now(session, at)
    occurred_at = at if at is not None else attempt.started_at
    final_draft = draft.model_copy(update={"occurred_at": format_time(occurred_at)})
    payload_hash = _hash_payload(
        event_key, UsageEntryKind.attempt_final, attempt_id, None, final_draft
    )
    existing_initial = await session.scalar(
        select(UsageEventRow).where(
            UsageEventRow.attempt_id == attempt_id,
            UsageEventRow.entry_kind == UsageEntryKind.attempt_final.value,
        )
    )
    if existing_initial is not None:
        duplicate = await _duplicate(session, event_key, payload_hash)
        if duplicate is None or duplicate.event_id != str(existing_initial.event_id):
            raise SwarmError(ErrorCode.idempotency_conflict)
        return duplicate
    duplicate = await _duplicate(session, event_key, payload_hash)
    if duplicate is not None:
        raise SwarmError(ErrorCode.idempotency_conflict)
    _check_admission(final_draft, reservation, attempt)
    if attempt.accounting_revision != 1:
        raise SwarmError(ErrorCode.state_conflict)
    if draft.task_id is not None:
        operation = await session.get(ExternalOperation, attempt.operation_id)
        if operation is None or operation.task_id != uuid.UUID(draft.task_id):
            raise SwarmError(ErrorCode.state_conflict)
    if final_draft.operation_id is None:
        final_draft = final_draft.model_copy(update={"operation_id": str(attempt.operation_id)})
    event = await _insert_event(
        session,
        event_key=event_key,
        payload_hash=payload_hash,
        event_id=uuid.uuid4(),
        entry_kind=UsageEntryKind.attempt_final,
        revision=1,
        attempt_id=attempt_id,
        correction_of=None,
        draft=final_draft,
        observed_at=when,
    )
    attempt.state = "final"
    attempt.outcome = draft.outcome.value if draft.outcome is not None else UsageOutcome.unknown.value
    attempt.sent = draft.sent.value
    attempt.finished_at = when

    pending = _pending_liability(final_draft, reservation)
    projection_values = _projection_values(
        event,
        final_draft.sent.value,
        parse_time(final_draft.occurred_at),
        pending,
        None,
    )
    session.add(UsageSettlement(attempt_id=attempt_id, **projection_values))
    await session.flush()
    await budget.apply_usage_accounting(
        session,
        attempt,
        reservation,
        locks,
        usage_event_id=uuid.UUID(event.event_id),
        paid=final_draft.paid,
        sent=final_draft.sent.value,
        outcome=(
            final_draft.outcome.value
            if final_draft.outcome is not None
            else UsageOutcome.unknown.value
        ),
        actual_cost_usd=(
            money_to_decimal(final_draft.cost_usd)
            if final_draft.cost_usd is not None
            else None
        ),
        pending_liability_usd=pending,
        at=when,
    )
    return event


async def record_adjustment(
    session: AsyncSession,
    attempt_id: uuid.UUID,
    *,
    event_key: str,
    usage: UsageDraft | Mapping[str, Any],
    invalidation_evidence_id: uuid.UUID | None = None,
    at: datetime | None = None,
) -> UsageEvent:
    draft = _draft(usage, event_key)
    attempt, reservation, locks = await budget.lock_attempt_accounting(session, attempt_id)
    initial_row = await session.scalar(
        select(UsageEventRow)
        .where(
            UsageEventRow.attempt_id == attempt_id,
            UsageEventRow.entry_kind == UsageEntryKind.attempt_final.value,
        )
    )
    if initial_row is None:
        raise SwarmError(ErrorCode.state_conflict)
    initial = _event_dto(initial_row)
    normalized = draft.model_copy(update={"occurred_at": initial.occurred_at})
    if normalized.kind.value != initial.kind.value or normalized.service != initial.service:
        raise SwarmError(ErrorCode.state_conflict)
    if normalized.operation_id is not None and normalized.operation_id != initial.operation_id:
        raise SwarmError(ErrorCode.state_conflict)
    if normalized.task_id is not None and normalized.task_id != initial.task_id:
        raise SwarmError(ErrorCode.state_conflict)
    if normalized.run_id is not None and normalized.run_id != initial.run_id:
        raise SwarmError(ErrorCode.state_conflict)
    correction_of = uuid.UUID(initial.event_id)
    if invalidation_evidence_id is not None and not isinstance(invalidation_evidence_id, uuid.UUID):
        raise SwarmError(ErrorCode.validation_error)
    payload_hash = _hash_payload(
        event_key,
        UsageEntryKind.adjustment,
        attempt_id,
        correction_of,
        normalized,
        invalidation_evidence_id,
    )
    duplicate = await _duplicate(session, event_key, payload_hash)
    if duplicate is not None:
        if duplicate.attempt_id != str(attempt_id) or duplicate.correction_of != initial.event_id:
            raise SwarmError(ErrorCode.idempotency_conflict)
        return duplicate
    projection = await session.scalar(
        select(UsageSettlement)
        .where(UsageSettlement.attempt_id == attempt_id)
        .with_for_update()
    )
    if projection is None:
        raise SwarmError(ErrorCode.state_conflict)
    if projection.effective_cost_usd is not None and normalized.cost_usd is None:
        if invalidation_evidence_id is None:
            raise SwarmError(ErrorCode.state_conflict)
    if attempt.accounting_revision < projection.accounting_revision:
        raise SwarmError(ErrorCode.state_conflict)
    revision = attempt.accounting_revision + 1
    if revision > 9_223_372_036_854_775_807:
        raise SwarmError(ErrorCode.validation_error)
    when = await _db_now(session, at)
    event = await _insert_event(
        session,
        event_key=event_key,
        payload_hash=payload_hash,
        event_id=uuid.uuid4(),
        entry_kind=UsageEntryKind.adjustment,
        revision=revision,
        attempt_id=attempt_id,
        correction_of=correction_of,
        draft=normalized,
        observed_at=when,
    )
    attempt.accounting_revision = revision
    attempt.outcome = normalized.outcome.value if normalized.outcome is not None else "unknown"
    attempt.sent = normalized.sent.value
    attempt.finished_at = when
    pending = _pending_liability(normalized, reservation)
    invalidation_ref = invalidation_evidence_id if normalized.cost_usd is None else None
    values = _projection_values(
        event,
        initial.sent.value,
        parse_time(initial.occurred_at),
        pending,
        invalidation_ref,
    )
    values.pop("initial_event_id")
    projection.latest_event_id = values.pop("latest_event_id")
    for key, value in values.items():
        setattr(projection, key, value)
    await session.flush()
    await budget.apply_usage_accounting(
        session,
        attempt,
        reservation,
        locks,
        usage_event_id=uuid.UUID(event.event_id),
        paid=normalized.paid,
        sent=normalized.sent.value,
        outcome=normalized.outcome.value if normalized.outcome is not None else "unknown",
        actual_cost_usd=(
            money_to_decimal(normalized.cost_usd) if normalized.cost_usd is not None else None
        ),
        pending_liability_usd=pending,
        invalidation_evidence=invalidation_evidence_id is not None,
        at=when,
    )
    return event


async def record_balance_snapshot(
    session: AsyncSession,
    *,
    event_key: str,
    usage: UsageDraft | Mapping[str, Any],
    at: datetime | None = None,
) -> UsageEvent:
    draft = _draft(usage, event_key)
    if draft.kind is not UsageKind.balance_snapshot:
        raise SwarmError(ErrorCode.validation_error)
    payload_hash = _hash_payload(
        event_key, UsageEntryKind.balance_snapshot, None, None, draft
    )
    duplicate = await _duplicate(session, event_key, payload_hash)
    if duplicate is not None:
        if duplicate.entry_kind is not UsageEntryKind.balance_snapshot:
            raise SwarmError(ErrorCode.idempotency_conflict)
        return duplicate
    when = await _db_now(session, at)
    return await _insert_event(
        session,
        event_key=event_key,
        payload_hash=payload_hash,
        event_id=uuid.uuid4(),
        entry_kind=UsageEntryKind.balance_snapshot,
        revision=1,
        attempt_id=None,
        correction_of=None,
        draft=draft,
        observed_at=when,
    )


async def get_usage_raw(session: AsyncSession, *, tail: int = 100) -> list[UsageEvent]:
    if isinstance(tail, bool) or not isinstance(tail, int) or not 1 <= tail <= 500:
        raise SwarmError(ErrorCode.validation_error)
    rows = (
        await session.scalars(
            select(UsageEventRow)
            .order_by(UsageEventRow.observed_at.desc(), UsageEventRow.event_id.desc())
            .limit(tail)
        )
    ).all()
    return [_event_dto(row) for row in rows]


def _range_filters(range_name: str, as_of: datetime) -> list[Any]:
    filters: list[Any] = [UsageSettlement.occurred_at <= as_of]
    seconds = _RANGE_SECONDS.get(range_name)
    if seconds is not None:
        filters.append(UsageSettlement.occurred_at > as_of - timedelta(seconds=seconds))
    return filters


def _metric_columns() -> list[Any]:
    request_sent = UsageSettlement.initial_sent.in_(("yes", "unknown"))
    llm = and_(UsageSettlement.kind == UsageKind.llm_request.value, request_sent)
    unknown_cost = and_(
        request_sent,
        UsageSettlement.paid.is_not(False),
        UsageSettlement.cost_basis != UsageCostBasis.free_confirmed.value,
        or_(
            UsageSettlement.effective_cost_usd.is_(None),
            UsageSettlement.pending_liability_usd > 0,
        ),
    )
    effective_paid = UsageSettlement.effective_cost_usd.is_not(None)
    return [
        func.count(
            case((and_(llm), 1), else_=None)
        ).label("llm_requests"),
        func.count(
            case(
                (and_(UsageSettlement.kind == UsageKind.registration.value, request_sent), 1),
                else_=None,
            )
        ).label("registrations"),
        func.count(
            case(
                (and_(UsageSettlement.kind == UsageKind.captcha_solve.value, request_sent), 1),
                else_=None,
            )
        ).label("captcha_solves"),
        func.count(
            case((and_(UsageSettlement.kind == UsageKind.other.value, request_sent), 1), else_=None)
        ).label("other_requests"),
        func.count(case((UsageSettlement.initial_sent == "no", 1), else_=None)).label(
            "not_sent_count"
        ),
        func.coalesce(
            func.sum(case((effective_paid, UsageSettlement.effective_cost_usd), else_=0)), 0
        ).label("known_cost_usd"),
        func.count(case((unknown_cost, 1), else_=None)).label("unknown_cost_count"),
        func.coalesce(
            func.sum(case((llm, UsageSettlement.tokens_in), else_=0)), 0
        ).label("tokens_in_known"),
        func.coalesce(
            func.sum(case((llm, UsageSettlement.tokens_out), else_=0)), 0
        ).label("tokens_out_known"),
        func.coalesce(
            func.bool_or(and_(llm, UsageSettlement.tokens_in.is_(None))), False
        ).label("tokens_in_unknown"),
        func.coalesce(
            func.bool_or(and_(llm, UsageSettlement.tokens_out.is_(None))), False
        ).label("tokens_out_unknown"),
        func.coalesce(
            func.bool_or(
                and_(llm, UsageSettlement.cache_read_tokens.is_(None))
            ),
            False,
        ).label("cache_read_unknown"),
        func.coalesce(
            func.bool_or(
                and_(llm, UsageSettlement.cache_write_tokens.is_(None))
            ),
            False,
        ).label("cache_write_unknown"),
    ]


async def _metric_rows(
    session: AsyncSession,
    filters: list[Any],
    *,
    dimension: Any | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[Any]:
    dim_expr = dimension if dimension is not None else literal(None)
    statement = select(dim_expr.label("_dimension"), *_metric_columns()).where(*filters)
    if dimension is not None:
        statement = statement.group_by(dimension).order_by(dimension.asc().nulls_first())
        if limit is not None:
            statement = statement.limit(limit).offset(offset)
    return list((await session.execute(statement)).mappings().all())


async def _credit_rows(
    session: AsyncSession,
    filters: list[Any],
    credit_units: Mapping[str, str],
    *,
    dimension: Any | None = None,
    dimensions: list[Any] | None = None,
) -> dict[Any, dict[tuple[str, str], tuple[Decimal, int]]]:
    dim_expr = dimension if dimension is not None else literal(None)
    scope_filters = list(filters)
    if dimension is not None and dimensions is not None:
        if not dimensions:
            return {}
        has_null = any(value is None for value in dimensions)
        nonnull = [value for value in dimensions if value is not None]
        dim_filter = []
        if nonnull:
            dim_filter.append(dimension.in_(nonnull))
        if has_null:
            dim_filter.append(dimension.is_(None))
        scope_filters.append(or_(*dim_filter))
    scope_filters.append(UsageSettlement.initial_sent.in_(("yes", "unknown")))
    grouped = await session.execute(
        select(
            dim_expr.label("_dimension"),
            UsageSettlement.service,
            UsageSettlement.credits_unit,
            func.coalesce(func.sum(UsageSettlement.credits_amount), 0).label("known_amount"),
        )
        .where(*scope_filters, UsageSettlement.credits_unit.is_not(None))
        .group_by(dim_expr, UsageSettlement.service, UsageSettlement.credits_unit)
    )
    result: dict[Any, dict[tuple[str, str], tuple[Decimal, int]]] = {}
    for row in grouped.mappings():
        key = row["_dimension"]
        result.setdefault(key, {})[(row["service"], row["credits_unit"])] = (
            Decimal(row["known_amount"] or 0),
            0,
        )
    for service, unit in sorted(credit_units.items()):
        stmt = (
            select(dim_expr.label("_dimension"), func.count().label("unknown_count"))
            .where(
                *scope_filters,
                UsageSettlement.service == service,
                UsageSettlement.credits_unit.is_(None),
            )
        )
        if dimension is not None:
            stmt = stmt.group_by(dimension)
        unknown_rows = (await session.execute(stmt)).mappings().all()
        for row in unknown_rows:
            count = int(row["unknown_count"])
            if not count:
                continue
            key = row["_dimension"]
            pair = (service, unit)
            known, old_count = result.setdefault(key, {}).get(pair, (Decimal(0), 0))
            result[key][pair] = (known, old_count + count)
    return result


def _make_aggregate(
    row: Mapping[str, Any],
    credits: dict[tuple[str, str], tuple[Decimal, int]],
    *,
    reserved: Decimal = Decimal(0),
    uncertain: int = 0,
) -> UsageAggregate:
    known_cost = Decimal(row["known_cost_usd"] or 0)
    unknown_cost = int(row["unknown_cost_count"] or 0)
    token_in_unknown = bool(row["tokens_in_unknown"])
    token_out_unknown = bool(row["tokens_out_unknown"])
    credits_unknown = sum(count for _, count in credits.values())
    partial = bool(
        unknown_cost
        or token_in_unknown
        or token_out_unknown
        or row["cache_read_unknown"]
        or row["cache_write_unknown"]
        or credits_unknown
    )
    try:
        return UsageAggregate(
            llm_requests=int(row["llm_requests"] or 0),
            registrations=int(row["registrations"] or 0),
            captcha_solves=int(row["captcha_solves"] or 0),
            other_requests=int(row["other_requests"] or 0),
            not_sent_count=int(row["not_sent_count"] or 0),
            known_cost_usd=decimal_to_money(known_cost),
            cost_usd=None if unknown_cost else decimal_to_money(known_cost),
            unknown_cost_count=unknown_cost,
            reserved_upper_bound_usd=decimal_to_money(reserved),
            uncertain_count=uncertain,
            tokens_in=None if token_in_unknown else int(row["tokens_in_known"] or 0),
            tokens_out=None if token_out_unknown else int(row["tokens_out_known"] or 0),
            credits_by_unit=[
                CreditsByUnit(
                    service=service,
                    unit=unit,
                    known_amount=decimal_to_money(amount),
                    unknown_count=count,
                )
                for (service, unit), (amount, count) in sorted(credits.items())
            ],
            coverage=UsageCoverage.partial if partial else UsageCoverage.complete,
        )
    except (ValueError, ValidationError) as exc:
        if isinstance(exc, ValidationError):
            raise error_from_validation(exc) from exc
        raise SwarmError(ErrorCode.validation_error) from exc


async def _active_reservation_totals(
    session: AsyncSession, *, as_of: datetime
) -> tuple[Decimal, int]:
    from swarmdeck.core.models.budget import BudgetReservation

    row = (
        await session.execute(
            select(
                func.coalesce(
                    func.sum(
                        case(
                            (UsageSettlement.attempt_id.is_(None), BudgetReservation.upper_bound_usd),
                            else_=UsageSettlement.pending_liability_usd,
                        )
                    ),
                    0,
                ).label("reserved"),
                func.count(
                    case((BudgetReservation.state.in_(("dispatched", "uncertain")), 1), else_=None)
                ).label("uncertain"),
            )
            .select_from(BudgetReservation)
            .outerjoin(UsageSettlement, UsageSettlement.attempt_id == BudgetReservation.attempt_id)
            .where(
                BudgetReservation.state.in_(("held", "dispatched", "uncertain")),
                BudgetReservation.created_at <= as_of,
            )
        )
    ).mappings().one()
    return Decimal(row["reserved"] or 0), int(row["uncertain"] or 0)


def _cursor_filters(range_name: str, bucket_name: str, timezone: str, units: Mapping[str, str]) -> dict[str, Any]:
    return {
        "range": range_name,
        "bucket": bucket_name,
        "timezone": timezone,
        "credit_units": [[service, unit] for service, unit in sorted(units.items())],
    }


def _cursor_hash(filters: dict[str, Any], watermark: str) -> str:
    raw = json.dumps(
        {"filters": filters, "watermark": watermark},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(raw).hexdigest()


def _decode_usage_cursor(
    cursor: str, filters: dict[str, Any], explicit_at: datetime | None
) -> tuple[datetime, int, int]:
    try:
        body = json.loads(decode_cursor(cursor))
        watermark = body["watermark"]
        if body["filters"] != filters or body["digest"] != _cursor_hash(filters, watermark):
            raise ValueError("scope")
        model_offset, account_offset = body["model_offset"], body["account_offset"]
        if any(
            isinstance(offset, bool)
            or not isinstance(offset, int)
            or offset < 0
            or offset % _PAGE_SIZE
            for offset in (model_offset, account_offset)
        ):
            raise ValueError("offset")
        moment = parse_time(watermark)
        if explicit_at is not None and format_time(explicit_at) != watermark:
            raise ValueError("watermark")
        return moment, model_offset, account_offset
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise SwarmError(ErrorCode.cursor_expired) from exc


def _encode_usage_cursor(
    filters: dict[str, Any], watermark: str, model_offset: int, account_offset: int
) -> str:
    body = {
        "filters": filters,
        "watermark": watermark,
        "model_offset": model_offset,
        "account_offset": account_offset,
        "digest": _cursor_hash(filters, watermark),
    }
    return encode_cursor(json.dumps(body, sort_keys=True, separators=(",", ":")).encode())


def _group_aggregate_map(
    rows: list[Mapping[str, Any]],
    credits: dict[Any, dict[tuple[str, str], tuple[Decimal, int]]],
) -> dict[Any, UsageAggregate]:
    return {
        row["_dimension"]: _make_aggregate(row, credits.get(row["_dimension"], {}))
        for row in rows
    }


async def get_usage_report(
    session: AsyncSession,
    *,
    range: UsageRange | str = UsageRange.day,
    bucket: UsageBucket | str = UsageBucket.day,
    timezone: str = "UTC",
    credit_units: Mapping[str, str] | None = None,
    cursor: str | None = None,
    at: datetime | None = None,
) -> UsageResponse:
    try:
        range_name = UsageRange(range).value
        bucket_name = UsageBucket(bucket).value
        zone = ZoneInfo(timezone)
    except (TypeError, ValueError, ZoneInfoNotFoundError) as exc:
        raise SwarmError(ErrorCode.validation_error) from exc
    units = dict(credit_units or {})
    if any(not service or not unit for service, unit in units.items()):
        raise SwarmError(ErrorCode.validation_error)
    filters_scope = _cursor_filters(range_name, bucket_name, timezone, units)
    if cursor is not None:
        as_of, model_offset, account_offset = _decode_usage_cursor(cursor, filters_scope, at)
    else:
        as_of = await _db_now(session, at)
        model_offset = account_offset = 0
    filters = _range_filters(range_name, as_of)

    local_bucket = func.date_trunc(bucket_name, func.timezone(timezone, UsageSettlement.occurred_at))
    bucket_expr = func.timezone(timezone, local_bucket)
    series_rows = await _metric_rows(session, filters, dimension=bucket_expr)
    series_keys = [row["_dimension"] for row in series_rows]
    series_credits = await _credit_rows(
        session, filters, units, dimension=bucket_expr, dimensions=series_keys
    )
    series_map = _group_aggregate_map(series_rows, series_credits)
    series = [
        UsageSeriesPoint(
            bucket_start=format_time(row["_dimension"]),
            bucket_label=(
                row["_dimension"].astimezone(zone).strftime("%Y-%m" if bucket_name == "month" else "%Y-%m-%d" if bucket_name == "day" else "%Y-%m-%d %H:00 %Z")
            ),
            totals=series_map[row["_dimension"]],
        )
        for row in series_rows
    ]

    total_row = (await _metric_rows(session, filters))[0]
    total_credits = await _credit_rows(session, filters, units)
    reserved, uncertain = await _active_reservation_totals(session, as_of=as_of)
    totals = _make_aggregate(
        total_row,
        total_credits.get(None, {}),
        reserved=reserved,
        uncertain=uncertain,
    )

    model_rows = await _metric_rows(
        session,
        filters,
        dimension=UsageSettlement.model,
        limit=_PAGE_SIZE + 1,
        offset=model_offset,
    )
    model_rows = model_rows[:_PAGE_SIZE]
    model_keys = [row["_dimension"] for row in model_rows]
    model_credits = await _credit_rows(
        session, filters, units, dimension=UsageSettlement.model, dimensions=model_keys
    )
    model_map = _group_aggregate_map(model_rows, model_credits)
    by_model = [UsageModelTotal(model=row["_dimension"], totals=model_map[row["_dimension"]]) for row in model_rows]

    account_rows = await _metric_rows(
        session,
        filters,
        dimension=UsageSettlement.account_ref,
        limit=_PAGE_SIZE + 1,
        offset=account_offset,
    )
    account_rows = account_rows[:_PAGE_SIZE]
    account_keys = [row["_dimension"] for row in account_rows]
    account_credits = await _credit_rows(
        session, filters, units, dimension=UsageSettlement.account_ref, dimensions=account_keys
    )
    account_map = _group_aggregate_map(account_rows, account_credits)
    by_account = [
        UsageAccountTotal(account_ref=row["_dimension"], totals=account_map[row["_dimension"]])
        for row in account_rows
    ]

    has_more_models = len(
        await _metric_rows(
            session,
            filters,
            dimension=UsageSettlement.model,
            limit=_PAGE_SIZE + 1,
            offset=model_offset,
        )
    ) > _PAGE_SIZE
    has_more_accounts = len(
        await _metric_rows(
            session,
            filters,
            dimension=UsageSettlement.account_ref,
            limit=_PAGE_SIZE + 1,
            offset=account_offset,
        )
    ) > _PAGE_SIZE
    next_cursor = None
    if has_more_models or has_more_accounts:
        next_cursor = _encode_usage_cursor(
            filters_scope,
            format_time(as_of),
            model_offset + (_PAGE_SIZE if has_more_models else 0),
            account_offset + (_PAGE_SIZE if has_more_accounts else 0),
        )
    try:
        return UsageResponse(
            schema_version=_SCHEMA_VERSION,
            timezone=timezone,
            as_of=format_time(as_of),
            series=series,
            totals=totals,
            by_model=by_model,
            by_account=by_account,
            next_cursor=next_cursor,
        )
    except ValidationError as exc:
        raise error_from_validation(exc) from exc


async def initial_draft(session: AsyncSession, attempt_id: uuid.UUID) -> UsageDraft:
    """Снимок начального учёта попытки в виде черновика: основа для ручной поправки (владелец вносит стоимость по данным провайдера)."""
    row = await session.scalar(
        select(UsageEventRow).where(
            UsageEventRow.attempt_id == attempt_id, UsageEventRow.entry_kind == UsageEntryKind.attempt_final.value
        )
    )
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return UsageDraft.model_validate(_event_dto(row).model_dump(mode="python", include=set(UsageDraft.model_fields)))


async def get_event_by_key(session: AsyncSession, event_key: str) -> UsageEvent | None:
    row = await session.scalar(select(UsageEventRow).where(UsageEventRow.event_key == event_key))
    return None if row is None else _event_dto(row)
