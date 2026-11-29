"""C09: проверка scoped cursor, bounded feed scan и согласованный snapshot."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta
from typing import Any

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards.base import GuardViolation
from dontdo.guards.feed import assert_cursor_available, assert_scan_cursor
from dontdo.guards.secrets import assert_no_secrets
from swarmdeck.wire.c08_outbox import EntityRef, EventType
from swarmdeck.wire.c09_feed import (
    CursorClaims,
    FeedEvent,
    FeedFilter,
    FeedPage,
    InvalidatePayload,
    LogPayload,
    Snapshot,
    SnapshotScope,
    filter_digest,
    sign_cursor,
    verify_cursor,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard, error_from_validation
from swarmdeck.wire.types import ID, format_time, int_to_rev, parse_time

FEED_ID = "system"
DEFAULT_LIMIT = 100
MAX_LIMIT = 200
DEFAULT_SCAN_LIMIT = 1000
MAX_SCAN_LIMIT = 10000
CURSOR_TTL = timedelta(days=30)

StateReader = Callable[[AsyncSession, SnapshotScope, str | None], Awaitable[Mapping[str, Any]]]


def _require_transaction(session: AsyncSession) -> None:
    if not session.in_transaction():
        raise SwarmError(ErrorCode.state_conflict)


def _validate_principal(principal_id: str) -> str:
    try:
        return TypeAdapter(ID).validate_python(principal_id)
    except ValidationError as exc:
        raise error_from_validation(exc) from exc


def _filters(value: FeedFilter | Mapping[str, Any] | None) -> FeedFilter:
    try:
        return value if isinstance(value, FeedFilter) else FeedFilter.model_validate(value or {})
    except ValidationError as exc:
        raise error_from_validation(exc) from exc


def _validate_key(signing_key: bytes) -> None:
    if not isinstance(signing_key, bytes) or len(signing_key) < 32:
        raise SwarmError(ErrorCode.validation_error)


def _expired_error(violation: GuardViolation, watermark: int) -> SwarmError:
    error = error_from_guard(violation)
    value = int_to_rev(watermark)
    error.current_revision = value
    error.watermark = value
    return error


def _matches(row: Mapping[str, Any], filters: FeedFilter) -> bool:
    if filters.event_types and row["event_type"] not in {item.value for item in filters.event_types}:
        return False
    if filters.entity_types and row["entity_type"] not in {item.value for item in filters.entity_types}:
        return False
    if filters.task_id is not None and row["task_id"] != uuid.UUID(filters.task_id):
        return False
    return filters.run_id is None or row["run_id"] == uuid.UUID(filters.run_id)


def _feed_event(
    row: Mapping[str, Any],
    *,
    cursor: str,
) -> FeedEvent:
    payload = row["payload"]
    try:
        assert_no_secrets(payload, rule="B7")
        event_type = EventType(row["event_type"])
        entity_ref = EntityRef(type=row["entity_type"], id=str(row["entity_id"]))
        typed_payload = (
            LogPayload.model_validate(payload)
            if event_type is EventType.log_appended
            else InvalidatePayload.model_validate(payload)
        )
        return FeedEvent(
            event_id=str(row["event_id"]),
            cursor=cursor,
            event_type=event_type,
            entity_ref=entity_ref,
            entity_revision=int_to_rev(row["entity_revision"]),
            occurred_at=format_time(row["occurred_at"]),
            task_id=str(row["task_id"]) if row["task_id"] is not None else None,
            run_id=str(row["run_id"]) if row["run_id"] is not None else None,
            correlation_id=str(row["correlation_id"]),
            payload=typed_payload,
        )
    except GuardViolation as violation:
        raise error_from_guard(violation) from None
    except (ValueError, ValidationError) as exc:
        if isinstance(exc, ValidationError):
            raise error_from_validation(exc) from exc
        raise SwarmError(ErrorCode.unsupported_schema) from exc


async def page(
    session: AsyncSession,
    *,
    principal_id: str,
    signing_key: bytes,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
    filters: FeedFilter | Mapping[str, Any] | None = None,
    scan_limit: int = DEFAULT_SCAN_LIMIT,
) -> FeedPage:
    """Возвращает восходящую bounded page; фильтрованный cursor продвигается только по checked seq."""
    _require_transaction(session)
    _validate_key(signing_key)
    principal_id = _validate_principal(principal_id)
    filters = _filters(filters)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise SwarmError(ErrorCode.validation_error)
    if isinstance(scan_limit, bool) or not isinstance(scan_limit, int):
        raise SwarmError(ErrorCode.validation_error)
    if not 1 <= scan_limit <= MAX_SCAN_LIMIT:
        raise SwarmError(ErrorCode.validation_error)

    filter_hash = filter_digest(filters)
    claims: CursorClaims | None = None
    if cursor is not None:
        claims = verify_cursor(
            cursor,
            signing_key=signing_key,
            feed_id=FEED_ID,
            principal_id=principal_id,
            filter_hash=filter_hash,
        )

    meta = (
        await session.execute(
            text(
                """
                SELECT c.feed_id, c.generation, c.last_seq,
                       MIN(e.seq) AS first_seq, clock_timestamp() AS db_now
                FROM feed_counters AS c
                LEFT JOIN feed_events AS e ON e.feed_id = c.feed_id
                WHERE c.feed_id = :feed_id
                GROUP BY c.feed_id, c.generation, c.last_seq
                """
            ),
            {"feed_id": FEED_ID},
        )
    ).mappings().one_or_none()
    if meta is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    generation = int(meta["generation"])
    last_seq = int(meta["last_seq"])
    watermark = int(meta["first_seq"]) - 1 if meta["first_seq"] is not None else last_seq
    db_now: datetime = meta["db_now"]

    if claims is None:
        after_seq = 0
        if watermark > 0:
            try:
                assert_cursor_available(after_seq, watermark)
            except GuardViolation as violation:
                raise _expired_error(violation, watermark) from None
        expires_at = db_now + CURSOR_TTL
    else:
        after_seq = int(claims.seq)
        expired = parse_time(claims.expires_at) <= db_now
        try:
            assert_cursor_available(after_seq, watermark, expired=expired)
        except GuardViolation as violation:
            raise _expired_error(violation, watermark) from None
        if int(claims.generation) != generation:
            violation = GuardViolation(
                "B25", "Курсор относится к прежнему поколению ленты.", code="cursor_expired"
            )
            raise _expired_error(violation, watermark) from None
        if after_seq > last_seq:
            raise SwarmError(ErrorCode.validation_error)
        expires_at = db_now + CURSOR_TTL

    scan_count = limit if not (
        filters.event_types or filters.entity_types or filters.task_id or filters.run_id
    ) else scan_limit
    rows = (
        await session.execute(
            text(
                """
                SELECT feed_id, seq, event_id, event_type, entity_type, entity_id,
                       entity_revision, occurred_at, task_id, run_id, correlation_id, payload
                FROM feed_events
                WHERE feed_id = :feed_id AND seq > :after_seq
                ORDER BY seq ASC
                LIMIT :row_limit
                """
            ),
            {"feed_id": FEED_ID, "after_seq": after_seq, "row_limit": scan_count + 1},
        )
    ).mappings().all()

    items: list[FeedEvent] = []
    last_checked = after_seq
    processed = 0
    for row in rows[:scan_count]:
        if len(items) >= limit:
            break
        checked = int(row["seq"])
        try:
            assert_scan_cursor(checked, checked)
        except GuardViolation as violation:
            raise error_from_guard(violation) from None
        last_checked = checked
        processed += 1
        if _matches(row, filters):
            item_cursor = sign_cursor(
                signing_key=signing_key,
                feed_id=FEED_ID,
                principal_id=principal_id,
                filter_hash=filter_hash,
                generation=generation,
                seq=checked,
                expires_at=expires_at,
            )
            items.append(_feed_event(row, cursor=item_cursor))

    has_more = len(rows) > processed
    if last_checked == after_seq and cursor is not None:
        next_cursor = cursor
    else:
        try:
            assert_scan_cursor(last_checked, last_checked)
        except GuardViolation as violation:
            raise error_from_guard(violation) from None
        next_cursor = sign_cursor(
            signing_key=signing_key,
            feed_id=FEED_ID,
            principal_id=principal_id,
            filter_hash=filter_hash,
            generation=generation,
            seq=last_checked,
            expires_at=expires_at,
        )
    return FeedPage(items=items, next_cursor=next_cursor, has_more=has_more)


read_page = page


async def snapshot(
    session: AsyncSession,
    *,
    principal_id: str,
    signing_key: bytes,
    state_reader: StateReader,
    scope: SnapshotScope | str = SnapshotScope.system,
    task_id: str | None = None,
) -> Snapshot:
    """Читает watermark и интеграторский state_reader в одной caller-owned REPEATABLE READ."""
    _require_transaction(session)
    _validate_key(signing_key)
    principal_id = _validate_principal(principal_id)
    try:
        scope = SnapshotScope(scope)
        if task_id is not None:
            task_id = TypeAdapter(ID).validate_python(task_id)
    except (TypeError, ValueError, ValidationError) as exc:
        if isinstance(exc, ValidationError):
            raise error_from_validation(exc) from exc
        raise SwarmError(ErrorCode.validation_error) from exc
    if (scope is SnapshotScope.task) != (task_id is not None):
        raise SwarmError(ErrorCode.validation_error)

    isolation = await session.scalar(text("SHOW transaction_isolation"))
    if str(isolation).lower() != "repeatable read":
        raise SwarmError(ErrorCode.state_conflict)

    meta = (
        await session.execute(
            text(
                """
                SELECT feed_id, generation, last_seq, transaction_timestamp() AS as_of
                FROM feed_counters WHERE feed_id = :feed_id
                """
            ),
            {"feed_id": FEED_ID},
        )
    ).mappings().one_or_none()
    if meta is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    entities = await state_reader(session, scope, task_id)
    if not isinstance(entities, Mapping) or not all(isinstance(key, str) for key in entities):
        raise SwarmError(ErrorCode.validation_error)

    filters = FeedFilter(task_id=task_id) if task_id is not None else FeedFilter()
    cursor = sign_cursor(
        signing_key=signing_key,
        feed_id=FEED_ID,
        principal_id=principal_id,
        filter_hash=filter_digest(filters),
        generation=int(meta["generation"]),
        seq=int(meta["last_seq"]),
        expires_at=meta["as_of"] + CURSOR_TTL,
    )
    return Snapshot(
        scope=scope,
        task_id=task_id,
        as_of=format_time(meta["as_of"]),
        cursor=cursor,
        entities=dict(entities),
    )


async def purge_old_feed(session: AsyncSession, *, limit: int = 100) -> int:
    """Удаляет только старый delivered-префикс; pending/dead_letter удерживают ленту."""
    _require_transaction(session)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise SwarmError(ErrorCode.validation_error)
    rows = (
        await session.execute(
            text(
                """
                WITH boundary AS (
                    SELECT COALESCE(
                        MIN(f.seq) FILTER (
                            WHERE f.occurred_at >= clock_timestamp() - interval '30 days'
                               OR EXISTS (
                                    SELECT 1 FROM outbox_deliveries d
                                    WHERE d.event_id = f.event_id AND d.state <> 'delivered'
                               )
                        ),
                        COALESCE(MAX(f.seq), 0) + 1
                    ) AS first_unsafe
                    FROM feed_events f
                    WHERE f.feed_id = :feed_id
                ),
                candidates AS (
                    SELECT f.feed_id, f.seq
                    FROM feed_events f CROSS JOIN boundary b
                    WHERE f.feed_id = :feed_id AND f.seq < b.first_unsafe
                    ORDER BY f.seq
                    LIMIT :limit
                )
                DELETE FROM feed_events f USING candidates c
                WHERE f.feed_id = c.feed_id AND f.seq = c.seq
                RETURNING f.seq
                """
            ),
            {"feed_id": FEED_ID, "limit": limit},
        )
    ).all()
    return len(rows)
