"""C08: lease-based claim, fenced ack/fail и безопасный retention outbox."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.wire.c08_outbox import (
    EVENT_ENTITY_TYPES,
    SCHEMA_VERSION,
    Consumer,
    EntityRef,
    EventType,
    OutboxClaim,
    OutboxEvent,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_validation
from swarmdeck.wire.types import format_time, int_to_rev, text_max

LEASE_SECONDS = 60
MAX_ATTEMPTS = 8
MAX_CLAIM = 200
_BACKOFF = (1, 2, 4, 8, 16, 32, 60)


def _require_transaction(session: AsyncSession) -> None:
    if not session.in_transaction():
        raise SwarmError(ErrorCode.state_conflict)


def _validate_at(at: datetime | None) -> None:
    if at is not None and (at.tzinfo is None or at.utcoffset() is None):
        raise SwarmError(ErrorCode.validation_error)


def _consumer(value: Consumer | str) -> Consumer:
    try:
        return Consumer(value)
    except (TypeError, ValueError) as exc:
        raise SwarmError(ErrorCode.validation_error) from exc


def _dead_letter_code(event_type: str, schema_version: str, entity_type: str) -> str | None:
    if schema_version != SCHEMA_VERSION:
        return ErrorCode.unsupported_schema.value
    try:
        kind = EventType(event_type)
        entity = EntityRef(type=entity_type, id=str(uuid.uuid4())).type
    except (ValueError, ValidationError):
        return ErrorCode.unsupported_schema.value
    if entity not in EVENT_ENTITY_TYPES[kind]:
        return ErrorCode.validation_error.value
    return None


async def claim(
    session: AsyncSession,
    consumer: Consumer | str,
    *,
    limit: int = 100,
    at: datetime | None = None,
) -> list[OutboxClaim]:
    """Забирает due delivery под SKIP LOCKED; вызывающий commit-ит до внешней отправки."""
    _require_transaction(session)
    consumer = _consumer(consumer)
    _validate_at(at)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_CLAIM:
        raise SwarmError(ErrorCode.validation_error)

    rows = (
        await session.execute(
            text(
                """
                SELECT d.event_id, d.consumer, d.state, d.attempt_no, d.lease_epoch,
                       e.type AS event_type, e.schema_version, e.entity_type, e.entity_id,
                       e.entity_revision, e.occurred_at, e.payload_ref, e.artifact_ids,
                       e.correlation_id
                FROM outbox_deliveries AS d
                JOIN outbox_events AS e USING (event_id)
                WHERE d.consumer = :consumer
                  AND (
                    (d.state = 'pending'
                     AND d.available_at <= COALESCE(CAST(:at AS timestamptz), clock_timestamp()))
                    OR
                    (d.state = 'inflight'
                     AND d.lease_expires_at <= COALESCE(CAST(:at AS timestamptz), clock_timestamp()))
                  )
                ORDER BY
                  CASE WHEN d.state = 'pending' THEN d.available_at ELSE d.lease_expires_at END,
                  d.event_id
                LIMIT :limit
                FOR UPDATE OF d SKIP LOCKED
                """
            ),
            {"consumer": consumer.value, "limit": limit, "at": at},
        )
    ).mappings().all()

    claimed: list[OutboxClaim] = []
    for row in rows:
        dead_code = _dead_letter_code(
            row["event_type"], row["schema_version"], row["entity_type"]
        )
        if dead_code is not None:
            await session.execute(
                text(
                    """
                    UPDATE outbox_deliveries
                    SET state = 'dead_letter', lease_id = NULL, lease_expires_at = NULL,
                        last_error_code = :error_code
                    WHERE event_id = :event_id AND consumer = :consumer
                    """
                ),
                {
                    "event_id": row["event_id"],
                    "consumer": consumer.value,
                    "error_code": dead_code,
                },
            )
            continue

        if row["attempt_no"] >= MAX_ATTEMPTS:
            await session.execute(
                text(
                    """
                    UPDATE outbox_deliveries
                    SET state = 'dead_letter', lease_id = NULL, lease_expires_at = NULL,
                        last_error_code = :error_code
                    WHERE event_id = :event_id AND consumer = :consumer
                    """
                ),
                {
                    "event_id": row["event_id"],
                    "consumer": consumer.value,
                    "error_code": ErrorCode.dependency_unavailable.value,
                },
            )
            continue

        lease_id = uuid.uuid4()
        result = (
            await session.execute(
                text(
                    """
                    UPDATE outbox_deliveries
                    SET state = 'inflight', lease_id = :lease_id,
                        lease_epoch = lease_epoch + 1,
                        attempt_no = attempt_no + 1,
                        lease_expires_at =
                            COALESCE(CAST(:at AS timestamptz), clock_timestamp())
                            + make_interval(secs => :lease_seconds)
                    WHERE event_id = :event_id AND consumer = :consumer
                    RETURNING attempt_no, lease_epoch, lease_expires_at
                    """
                ),
                {
                    "lease_id": lease_id,
                    "event_id": row["event_id"],
                    "consumer": consumer.value,
                    "at": at,
                    "lease_seconds": LEASE_SECONDS,
                },
            )
        ).one()
        event = OutboxEvent(
            event_id=str(row["event_id"]),
            schema_version=row["schema_version"],
            event_type=row["event_type"],
            entity_ref=EntityRef(type=row["entity_type"], id=str(row["entity_id"])),
            entity_revision=int_to_rev(row["entity_revision"]),
            occurred_at=format_time(row["occurred_at"]),
            payload_ref=str(row["payload_ref"]) if row["payload_ref"] is not None else None,
            artifact_ids=[str(value) for value in row["artifact_ids"]],
            correlation_id=str(row["correlation_id"]),
        )
        claimed.append(
            OutboxClaim(
                event=event,
                consumer=consumer,
                attempt_no=result.attempt_no,
                lease_id=str(lease_id),
                lease_epoch=int_to_rev(result.lease_epoch),
                lease_expires_at=format_time(result.lease_expires_at),
            )
        )
    return claimed


async def ack(
    session: AsyncSession,
    claim: OutboxClaim,
    *,
    remote_message_ref: str | None = None,
    at: datetime | None = None,
) -> None:
    """Подтверждает только активную lease; устаревший worker получает state_conflict."""
    _require_transaction(session)
    _validate_at(at)
    if remote_message_ref is not None:
        try:
            TypeAdapter(text_max(512)).validate_python(remote_message_ref)
        except ValidationError as exc:
            raise error_from_validation(exc) from exc
    result = await session.execute(
        text(
            """
            UPDATE outbox_deliveries
            SET state = 'delivered', lease_id = NULL, lease_expires_at = NULL,
                remote_message_ref = :remote_ref
            WHERE event_id = :event_id AND consumer = :consumer AND state = 'inflight'
              AND lease_id = :lease_id AND lease_epoch = :lease_epoch
              AND lease_expires_at > COALESCE(CAST(:at AS timestamptz), clock_timestamp())
            RETURNING event_id
            """
        ),
        {
            "event_id": uuid.UUID(claim.event.event_id),
            "consumer": claim.consumer.value,
            "lease_id": uuid.UUID(claim.lease_id),
            "lease_epoch": int(claim.lease_epoch),
            "remote_ref": remote_message_ref,
            "at": at,
        },
    )
    if result.scalar_one_or_none() is None:
        raise SwarmError(ErrorCode.state_conflict)


async def defer(
    session: AsyncSession,
    claim: OutboxClaim,
    *,
    available_at: datetime,
    reason: str,
    at: datetime | None = None,
) -> None:
    """Вернуть событие в pending без учёта попытки, сохранив durable дату доставки."""
    _require_transaction(session)
    _validate_at(available_at)
    _validate_at(at)
    if reason not in {"quiet_hours", "digest_wait"}:
        raise SwarmError(ErrorCode.validation_error)
    result = await session.execute(text("""
UPDATE outbox_deliveries
SET state = 'pending', available_at = :available_at, lease_id = NULL,
    lease_expires_at = NULL, last_error_code = :reason
WHERE event_id = :event_id AND consumer = :consumer AND state = 'inflight'
  AND lease_id = :lease_id AND lease_epoch = :lease_epoch
  AND lease_expires_at > COALESCE(CAST(:at AS timestamptz), clock_timestamp())
RETURNING event_id
"""), {
        "available_at": available_at,
        "reason": reason,
        "event_id": uuid.UUID(claim.event.event_id),
        "consumer": claim.consumer.value,
        "lease_id": uuid.UUID(claim.lease_id),
        "lease_epoch": int(claim.lease_epoch),
        "at": at,
    })
    if result.scalar_one_or_none() is None:
        raise SwarmError(ErrorCode.state_conflict)


async def deferred_reason(session: AsyncSession, claim: OutboxClaim) -> str | None:
    return await session.scalar(text("""
SELECT last_error_code FROM outbox_deliveries
WHERE event_id = :event_id AND consumer = :consumer AND state = 'inflight'
  AND lease_id = :lease_id AND lease_epoch = :lease_epoch
"""), {
        "event_id": uuid.UUID(claim.event.event_id),
        "consumer": claim.consumer.value,
        "lease_id": uuid.UUID(claim.lease_id),
        "lease_epoch": int(claim.lease_epoch),
    })


async def fail(
    session: AsyncSession,
    claim: OutboxClaim,
    *,
    error_code: ErrorCode | str = ErrorCode.dependency_unavailable,
    retry_after_seconds: int | None = None,
    at: datetime | None = None,
) -> str:
    """Возвращает delivery в pending с backoff либо фиксирует dead_letter на восьмой попытке."""
    _require_transaction(session)
    _validate_at(at)
    try:
        error_code = ErrorCode(error_code)
    except (TypeError, ValueError) as exc:
        raise SwarmError(ErrorCode.validation_error) from exc
    if retry_after_seconds is None:
        retry_after_seconds = 0
    if (
        isinstance(retry_after_seconds, bool)
        or not isinstance(retry_after_seconds, int)
        or not 0 <= retry_after_seconds <= 2_147_483_647
    ):
        raise SwarmError(ErrorCode.validation_error)

    row = (
        await session.execute(
            text(
                """
                UPDATE outbox_deliveries
                SET state = CASE WHEN attempt_no >= :max_attempts
                                 THEN 'dead_letter' ELSE 'pending' END,
                    available_at = CASE WHEN attempt_no >= :max_attempts
                                        THEN available_at
                                        ELSE COALESCE(CAST(:at AS timestamptz), clock_timestamp())
                                          + make_interval(secs => GREATEST(
                                              CASE attempt_no
                                                WHEN 1 THEN 1 WHEN 2 THEN 2 WHEN 3 THEN 4
                                                WHEN 4 THEN 8 WHEN 5 THEN 16 WHEN 6 THEN 32
                                                ELSE 60
                                              END,
                                              :retry_after
                                            ))
                                   END,
                    lease_id = NULL, lease_expires_at = NULL, last_error_code = :error_code
                WHERE event_id = :event_id AND consumer = :consumer AND state = 'inflight'
                  AND lease_id = :lease_id AND lease_epoch = :lease_epoch
                  AND lease_expires_at > COALESCE(CAST(:at AS timestamptz), clock_timestamp())
                RETURNING state
                """
            ),
            {
                "max_attempts": MAX_ATTEMPTS,
                "at": at,
                "retry_after": retry_after_seconds,
                "error_code": error_code.value,
                "event_id": uuid.UUID(claim.event.event_id),
                "consumer": claim.consumer.value,
                "lease_id": uuid.UUID(claim.lease_id),
                "lease_epoch": int(claim.lease_epoch),
            },
        )
    ).scalar_one_or_none()
    if row is None:
        raise SwarmError(ErrorCode.state_conflict)
    return row


async def retry_dead_letter(
    session: AsyncSession,
    event_id: uuid.UUID | str,
    consumer: Consumer | str,
) -> None:
    """Повторяет ту же delivery и event_id; lease_epoch остаётся монотонной."""
    _require_transaction(session)
    consumer = _consumer(consumer)
    try:
        event_id = uuid.UUID(str(event_id))
    except ValueError as exc:
        raise SwarmError(ErrorCode.validation_error) from exc
    result = await session.execute(
        text(
            """
            UPDATE outbox_deliveries
            SET state = 'pending', attempt_no = 0, available_at = clock_timestamp(),
                lease_id = NULL, lease_expires_at = NULL, last_error_code = NULL,
                remote_message_ref = NULL
            WHERE event_id = :event_id AND consumer = :consumer AND state = 'dead_letter'
            RETURNING event_id
            """
        ),
        {"event_id": event_id, "consumer": consumer.value},
    )
    if result.scalar_one_or_none() is None:
        raise SwarmError(ErrorCode.state_conflict)


async def purge_delivered(session: AsyncSession, *, limit: int = 100) -> int:
    """Удаляет только полностью delivered outbox старше 30 дней под ролью retention."""
    _require_transaction(session)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise SwarmError(ErrorCode.validation_error)
    rows = (
        await session.execute(
            text(
                """
                WITH candidates AS (
                    SELECT e.event_id
                    FROM outbox_events AS e
                    WHERE e.occurred_at < clock_timestamp() - interval '30 days'
                      AND NOT EXISTS (
                        SELECT 1 FROM outbox_deliveries AS d
                        WHERE d.event_id = e.event_id AND d.state <> 'delivered'
                      )
                    ORDER BY e.occurred_at, e.event_id
                    LIMIT :limit
                )
                DELETE FROM outbox_events AS e USING candidates AS c
                WHERE e.event_id = c.event_id
                RETURNING e.event_id
                """
            ),
            {"limit": limit},
        )
    ).all()
    return len(rows)
