"""L9-HERMES-DELIVERY: durable-доставка тревог роя (`swarm_alerts`) с маркерами дублей.

Строка тревоги — обязательство доставки: pending → attempting → delivered/failed.
Повтор допускается только по неистёкшему обязательству (`expires_at`) и не раньше
`next_attempt_at` (флуд-контроль: backoff и telegram retry_after). Любая повторная
попытка несёт маркер возможного дубля: предыдущая могла дойти до Telegram, а
подтверждение — потеряться при падении воркера. Исчерпание попыток или срока —
видимый `failed` с причиной, а не тишина.

Здесь сознательно at-least-once с видимым маркером дубля вместо «unknown и
никогда не повторять»: потерянная тревога для владельца хуже возможного повтора.
Старые записи совместимы: `sent_at` остаётся источником факта отправки для старых
читателей (postman), строки с `sent_at` не переотправляются.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from math import ceil

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time

MAX_ATTEMPTS = 5
ATTEMPT_LEASE_SECONDS = 120  # attempting дольше этого — воркер умер; возврат в pending с маркером дубля
SEND_TIMEOUT_SECONDS = 45  # один HTTP-вызов должен уложиться в обновлённый lease
BACKOFF_SECONDS = (5, 15, 60, 300)  # пауза после попытки N (флуд-контроль); дальше — последняя ступень
MAX_CLAIM = 100
STATES = ("pending", "attempting", "delivered", "failed")


@dataclass(frozen=True)
class AlertDelivery:
    """Взятая в работу попытка доставки; `maybe_duplicate` — предыдущая попытка могла дойти."""

    alert_id: uuid.UUID
    kind: str
    key: str
    text: str
    attempt_no: int
    maybe_duplicate: bool
    attempt_started_at: datetime


def backoff_seconds(attempt_no: int, retry_after_seconds: int | float | None = None) -> int:
    """Пауза перед следующей попыткой: ступень backoff, но не меньше telegram retry_after."""
    if isinstance(attempt_no, bool) or not isinstance(attempt_no, int) or attempt_no < 1:
        raise SwarmError(ErrorCode.validation_error)
    step = BACKOFF_SECONDS[min(attempt_no, len(BACKOFF_SECONDS)) - 1]
    if retry_after_seconds is None:
        return step
    if (isinstance(retry_after_seconds, bool) or not isinstance(retry_after_seconds, (int, float))
            or not 0 <= retry_after_seconds <= 2**31 - 1):
        raise SwarmError(ErrorCode.validation_error)
    return max(step, ceil(retry_after_seconds))


def _validate_at(at: datetime | None) -> None:
    if at is not None and (at.tzinfo is None or at.utcoffset() is None):
        raise SwarmError(ErrorCode.validation_error)


def _now_sql() -> str:
    return "COALESCE(CAST(:at AS timestamptz), clock_timestamp())"


async def claim(
    session: AsyncSession, *, limit: int = 10, at: datetime | None = None
) -> list[AlertDelivery]:
    """Берёт due-обязательства в attempting (attempt_no + 1). Вызывающий commit-ит до отправки.

    Побочные эффекты того же прохода: истёкшие и исчерпанные обязательства становятся
    видимым failed; зависшие attempting (воркер умер) возвращаются в pending с маркером
    возможного дубля; старые строки с sent_at признаются доставленными и не повторяются.
    """
    if not session.in_transaction():
        raise SwarmError(ErrorCode.state_conflict)
    _validate_at(at)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_CLAIM:
        raise SwarmError(ErrorCode.validation_error)
    now = _now_sql()
    await session.execute(text("""
UPDATE swarm_alerts SET delivery_state = 'delivered', last_error = NULL
WHERE sent_at IS NOT NULL AND (delivery_state <> 'delivered' OR last_error IS NOT NULL)
"""))
    await session.execute(text(f"""
UPDATE swarm_alerts
SET delivery_state = 'failed', attempt_started_at = NULL,
    last_error = CASE WHEN last_error = 'rate_limited' AND next_attempt_at > {now}
                      THEN 'rate_limited' ELSE 'expired' END,
    maybe_duplicate = maybe_duplicate OR delivery_state = 'attempting'
WHERE expires_at <= {now} AND (delivery_state = 'pending' OR (
    delivery_state = 'attempting' AND attempt_started_at <= {now} - make_interval(secs => :lease_seconds)
))
"""), {"at": at, "lease_seconds": ATTEMPT_LEASE_SECONDS})
    await session.execute(text(f"""
UPDATE swarm_alerts
SET delivery_state = 'pending', maybe_duplicate = true, attempt_started_at = NULL,
    next_attempt_at = {now} + make_interval(secs => :lease_seconds),
    last_error = NULL
WHERE delivery_state = 'attempting'
  AND attempt_started_at < {now} - make_interval(secs => :lease_seconds)
"""), {"at": at, "lease_seconds": ATTEMPT_LEASE_SECONDS})
    await session.execute(text("""
UPDATE swarm_alerts
SET delivery_state = 'failed', last_error = 'attempts_exhausted', attempt_started_at = NULL
WHERE delivery_state = 'pending' AND attempt_no >= :max_attempts
"""), {"max_attempts": MAX_ATTEMPTS})
    rows = (
        await session.execute(
            text(f"""
SELECT id, kind, key, text
FROM swarm_alerts
WHERE delivery_state = 'pending' AND sent_at IS NULL
  AND next_attempt_at <= {now} AND expires_at > {now} AND attempt_no < :max_attempts
  AND NOT EXISTS (
      SELECT 1 FROM swarm_alerts AS cooldown
      WHERE cooldown.last_error = 'rate_limited' AND cooldown.next_attempt_at > {now}
  )
ORDER BY next_attempt_at, created_at, id
LIMIT :limit
FOR UPDATE SKIP LOCKED
"""),
            {"at": at, "limit": limit, "max_attempts": MAX_ATTEMPTS},
        )
    ).mappings().all()
    claimed: list[AlertDelivery] = []
    for row in rows:
        updated = (
            await session.execute(
                text(f"""
UPDATE swarm_alerts
SET delivery_state = 'attempting', attempt_no = attempt_no + 1,
    attempt_started_at = {now}, maybe_duplicate = (attempt_no + 1 > 1),
    last_error = NULL
WHERE id = :id AND delivery_state = 'pending'
RETURNING attempt_no, maybe_duplicate, attempt_started_at
"""),
                {"id": row["id"], "at": at},
            )
        ).one()
        claimed.append(
            AlertDelivery(
                alert_id=row["id"], kind=row["kind"], key=row["key"], text=row["text"],
                attempt_no=int(updated.attempt_no), maybe_duplicate=bool(updated.maybe_duplicate),
                attempt_started_at=updated.attempt_started_at,
            )
        )
    return claimed


async def prepare_send(
    session: AsyncSession, item: AlertDelivery, *, at: datetime | None = None,
) -> datetime | None:
    """Перепроверить захват, срок и общую паузу перед HTTP; обновить lease только при отправке."""
    if not session.in_transaction():
        raise SwarmError(ErrorCode.state_conflict)
    _validate_at(at)
    params = {"id": item.alert_id, "started": item.attempt_started_at, "attempt_no": item.attempt_no}
    # Acquire the row before reading the clock and (at Read Committed) take a new
    # snapshot for the cooldown. An UPDATE can otherwise wait with a stale gate.
    locked = await session.scalar(text("""
    SELECT id FROM swarm_alerts
    WHERE id = :id AND delivery_state = 'attempting' AND sent_at IS NULL
      AND attempt_started_at = :started AND attempt_no = :attempt_no
    FOR UPDATE
    """), params)
    if locked is None:
        return None
    result = await session.execute(text(f"""
    WITH stamp AS MATERIALIZED (SELECT {_now_sql()} AS ts),
    gate AS (
        SELECT ts, (SELECT max(next_attempt_at) FROM swarm_alerts
                    WHERE last_error = 'rate_limited' AND next_attempt_at > ts) AS pause_until
        FROM stamp
    )
    UPDATE swarm_alerts
    SET delivery_state = CASE WHEN expires_at <= ts THEN 'failed'
                              WHEN pause_until IS NOT NULL THEN 'pending' ELSE 'attempting' END,
        attempt_no = CASE WHEN expires_at <= ts OR pause_until IS NOT NULL
                          THEN attempt_no - 1 ELSE attempt_no END,
        last_error = CASE WHEN expires_at <= ts THEN 'expired'
                          WHEN pause_until IS NOT NULL THEN 'rate_limited' ELSE NULL END,
        next_attempt_at = COALESCE(pause_until, next_attempt_at),
        attempt_started_at = CASE WHEN expires_at <= ts OR pause_until IS NOT NULL THEN NULL ELSE ts END
    FROM gate
    WHERE id = :id
      AND attempt_started_at > ts - make_interval(secs => :lease_seconds)
    RETURNING attempt_started_at
    """), {"id": locked, "at": at, "lease_seconds": ATTEMPT_LEASE_SECONDS})
    return result.scalar_one_or_none()


_ATTEMPT_FENCE = "(CAST(:started AS timestamptz) IS NULL OR attempt_started_at = :started)"


async def mark_delivered(
    session: AsyncSession, alert_id: uuid.UUID, *, attempt_started_at: datetime | None = None,
    at: datetime | None = None,
) -> None:
    """Подтверждает доставку только активного attempting; sent_at остаётся для совместимости."""
    if not session.in_transaction():
        raise SwarmError(ErrorCode.state_conflict)
    _validate_at(at)
    result = await session.execute(
        text(f"""
UPDATE swarm_alerts
SET delivery_state = 'delivered', sent_at = {_now_sql()}, attempt_started_at = NULL, last_error = NULL
WHERE id = :id AND delivery_state = 'attempting' AND {_ATTEMPT_FENCE}
RETURNING id
"""),
        {"id": alert_id, "at": at, "started": attempt_started_at},
    )
    if result.scalar_one_or_none() is None:
        state = await session.scalar(text("SELECT delivery_state FROM swarm_alerts WHERE id = :id"), {"id": alert_id})
        if state != "delivered":  # повторное подтверждение уже доставленного — безопасно
            raise SwarmError(ErrorCode.state_conflict)


async def mark_failed_attempt(
    session: AsyncSession,
    alert_id: uuid.UUID,
    *,
    error_code: str,
    retry_after_seconds: int | float | None = None,
    attempt_started_at: datetime | None = None,
    at: datetime | None = None,
) -> str:
    """Сбой попытки: backoff до следующей либо видимый failed (попытки/срок исчерпаны)."""
    if not session.in_transaction():
        raise SwarmError(ErrorCode.state_conflict)
    _validate_at(at)
    if not error_code or len(error_code) > 128:
        raise SwarmError(ErrorCode.validation_error)
    row = (
        await session.execute(
            text(f"""
SELECT attempt_no, expires_at <= {_now_sql()} AS expired
FROM swarm_alerts WHERE id = :id AND delivery_state = 'attempting' AND {_ATTEMPT_FENCE}
FOR UPDATE
"""),
            {"id": alert_id, "at": at, "started": attempt_started_at},
        )
    ).one_or_none()
    if row is None:
        raise SwarmError(ErrorCode.state_conflict)
    if row.attempt_no >= MAX_ATTEMPTS or row.expired:
        # Even a terminal 429 carries the deadline for the rest of this Telegram queue.
        state = "failed"
        delay = backoff_seconds(int(row.attempt_no), retry_after_seconds) if error_code == "rate_limited" else 0
    else:
        state, delay = "pending", backoff_seconds(int(row.attempt_no), retry_after_seconds)
    await session.execute(
        text(f"""
UPDATE swarm_alerts
SET delivery_state = :state, last_error = :error_code, attempt_started_at = NULL,
    next_attempt_at = {_now_sql()} + make_interval(secs => :delay)
WHERE id = :id AND delivery_state = 'attempting'
"""),
        {"id": alert_id, "at": at, "state": state, "error_code": error_code, "delay": delay},
    )
    return state


async def release_unattempted(
    session: AsyncSession,
    items: Sequence[AlertDelivery],
    *,
    error_code: str,
    retry_after_seconds: int | float | None = None,
    at: datetime | None = None,
) -> int:
    """Вернуть в pending обязательства, взятые пакетом, но не отправленные из-за флуд-контроля.

    Отправки не было — нового маркера дубля не выставляется (уже стоящий с предыдущей
    неудачной попытки сохраняется), а списанной попытки нет: `attempt_no` откатывается
    на значение до захвата. Повтор откладывается на `retry_after` Telegram (или
    минимальную ступень backoff), чтобы не молотить API.

    Фильтр `maybe_duplicate = false` здесь недопустим: маркер дубля выставляется уже
    при повторном `claim()`, то есть как раз у обязательств, которые флуд-контроль
    не дал отправить. Такие строки застревали в `attempting` на весь lease (120 с)
    и возвращались в работу только через ~4 минуты, хотя отправки не было.
    Наследственный маркер не сбрасывается — UPDATE не трогает колонку.
    """
    if not session.in_transaction():
        raise SwarmError(ErrorCode.state_conflict)
    _validate_at(at)
    if not error_code or len(error_code) > 128:
        raise SwarmError(ErrorCode.validation_error)
    if not items:
        return 0
    delay = backoff_seconds(1, retry_after_seconds)
    result = await session.execute(
        text(f"""
        UPDATE swarm_alerts
        SET delivery_state = 'pending', attempt_no = GREATEST(attempt_no - 1, 0),
            attempt_started_at = NULL, next_attempt_at = {_now_sql()} + make_interval(secs => :delay),
            last_error = :error_code
        FROM unnest(CAST(:alert_ids AS uuid[]), CAST(:started AS timestamptz[]),
                    CAST(:attempts AS integer[])) AS claims(alert_id, started, attempt)
        WHERE id = claims.alert_id AND delivery_state = 'attempting'
          AND attempt_started_at = claims.started AND attempt_no = claims.attempt
        """),
        {
            "alert_ids": [item.alert_id for item in items],
            "started": [item.attempt_started_at for item in items],
            "attempts": [item.attempt_no for item in items],
            "at": at, "delay": delay,
            "error_code": error_code,
        },
    )
    return result.rowcount or 0


async def overview(session: AsyncSession, *, limit: int = 100) -> list[dict]:
    """Состояния обязательств для панели: видно pending/attempting/delivered/failed, дубль-маркер и причину."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
        raise SwarmError(ErrorCode.validation_error)
    rows = (
        await session.execute(
            text("""
SELECT id, kind, key, text,
       CASE WHEN sent_at IS NOT NULL THEN 'delivered' ELSE delivery_state END AS state,
       attempt_no, maybe_duplicate, last_error, created_at, sent_at, expires_at, next_attempt_at
FROM swarm_alerts
ORDER BY created_at DESC, id
LIMIT :limit
"""),
            {"limit": limit},
        )
    ).mappings().all()
    return [
        {
            "alert_id": str(row["id"]), "kind": row["kind"], "key": row["key"], "text": row["text"],
            "state": row["state"], "attempt_no": int(row["attempt_no"]),
            "maybe_duplicate": bool(row["maybe_duplicate"]), "last_error": row["last_error"],
            "created_at": format_time(row["created_at"]),
            "sent_at": format_time(row["sent_at"]) if row["sent_at"] is not None else None,
            "expires_at": format_time(row["expires_at"]), "next_attempt_at": format_time(row["next_attempt_at"]),
        }
        for row in rows
    ]
