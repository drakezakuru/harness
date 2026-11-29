"""C05: согласия владельца — запрос, решение, отзыв, расходование (→ B31, B41).

Согласие привязано к действию, цели, её версии и содержимому (`payload_hash`); любое изменение
требует нового согласия. Срок проверяется по времени БД в самой транзакции (без cron): просроченное
`pending/approved` считается `expired` везде, а `expire_due` лишь фиксирует это в строках.
Сервисы не делают commit; отказы, зависящие от состояния, откатывают транзакцию вместе с вызывающим.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards import approvals as guards
from dontdo.guards.base import GuardViolation
from swarmdeck.core.models.approvals import OwnerApproval
from swarmdeck.services import decision_history, events
from swarmdeck.wire import c05_approval as dto
from swarmdeck.wire.c05_approval import TARGET_TYPES, ApprovalKind, ApprovalStatus, Decision
from swarmdeck.wire.canonical import canonical_json
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard, error_from_validation
from swarmdeck.wire.types import Digest, format_time, int_to_rev

DEFAULT_TTL = timedelta(minutes=15)
_DIGEST = TypeAdapter(Digest)
_OPEN = (ApprovalStatus.pending.value, ApprovalStatus.approved.value)


@dataclass(frozen=True)
class ActionTarget:
    """Что именно согласуется: действие над версией цели с данным содержимым."""

    action_kind: ApprovalKind
    target_id: uuid.UUID
    target_revision: int
    payload_hash: str

    def as_request(self) -> guards.ActionRequest:
        return guards.ActionRequest(
            action_kind=self.action_kind.value,
            target_type=TARGET_TYPES[self.action_kind],
            target_id=str(self.target_id),
            target_revision=self.target_revision,
            payload_hash=self.payload_hash,
        )


def hash_action(
    kind: ApprovalKind, target_id: uuid.UUID, target_revision: int, payload: dict[str, Any]
) -> str:
    """Единый способ посчитать `payload_hash` (канонический JSON, без float)."""
    body = {
        "action_kind": kind.value,
        "target": {"type": TARGET_TYPES[kind], "id": str(target_id)},
        "target_revision": str(target_revision),
        "payload": payload,
    }
    return "sha256:" + hashlib.sha256(canonical_json(body)).hexdigest()


def effective_status(row: OwnerApproval, now: datetime) -> ApprovalStatus:
    if row.status in _OPEN and row.expires_at <= now:
        return ApprovalStatus.expired
    return ApprovalStatus(row.status)


def to_dto(row: OwnerApproval, now: datetime) -> dto.OwnerApproval:
    return dto.OwnerApproval(
        approval_id=str(row.approval_id),
        revision=int_to_rev(row.revision),
        owner_id=str(row.owner_id),
        action_kind=ApprovalKind(row.action_kind),
        target_ref=dto.TargetRef(type=row.target_type, id=str(row.target_id)),
        target_revision=int_to_rev(row.target_revision),
        payload_hash=row.payload_hash,
        expires_at=format_time(row.expires_at),
        status=effective_status(row, now),
        consumed_by_operation_id=(
            None if row.consumed_by_operation_id is None else str(row.consumed_by_operation_id)
        ),
        created_at=format_time(row.created_at),
    )


async def _load(
    session: AsyncSession, owner_id: uuid.UUID, approval_id: uuid.UUID, *, at: datetime | None
) -> tuple[OwnerApproval, datetime]:
    stmt = (
        select(OwnerApproval, func.clock_timestamp())
        .where(OwnerApproval.approval_id == approval_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    found = (await session.execute(stmt)).first()
    if found is None or found[0].owner_id != owner_id:
        raise SwarmError(ErrorCode.not_found)  # чужое и отсутствующее неразличимы
    return found[0], at or found[1]


async def _emit(session: AsyncSession, row: OwnerApproval, event_type: str, status: str) -> None:
    await events.emit(
        session,
        events.DomainEvent(
            event_type=event_type,
            entity_type="approval",
            entity_id=row.approval_id,
            entity_revision=row.revision,
            correlation_id=uuid.uuid4(),
            payload={"action_kind": row.action_kind, "status": status},
        ),
    )


async def create_approval(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID,
    target: ActionTarget,
    ttl: timedelta = DEFAULT_TTL,
    approved: bool = False,
) -> OwnerApproval:
    """Запрос согласия. `approved=True` — владелец сам нажал действие: согласие и действие в одной транзакции."""
    if ttl < timedelta(0):
        raise SwarmError(ErrorCode.validation_error)
    try:
        _DIGEST.validate_python(target.payload_hash)
    except ValidationError as exc:
        raise error_from_validation(exc) from exc
    now = (await session.execute(select(func.clock_timestamp()))).scalar_one()
    row = OwnerApproval(
        approval_id=uuid.uuid4(),
        owner_id=owner_id,
        action_kind=target.action_kind.value,
        target_type=TARGET_TYPES[target.action_kind],
        target_id=target.target_id,
        target_revision=target.target_revision,
        payload_hash=target.payload_hash,
        status=(ApprovalStatus.approved if approved else ApprovalStatus.pending).value,
        expires_at=now + ttl,
        decided_at=now if approved else None,
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)
    await _emit(session, row, "approval.approved" if approved else "approval.requested", row.status)
    return row


async def get_approval(
    session: AsyncSession, *, owner_id: uuid.UUID, approval_id: uuid.UUID, at: datetime | None = None
) -> dto.OwnerApproval:
    stmt = select(OwnerApproval, func.clock_timestamp()).where(
        OwnerApproval.approval_id == approval_id
    )
    found = (await session.execute(stmt.execution_options(populate_existing=True))).first()
    if found is None or found[0].owner_id != owner_id:
        raise SwarmError(ErrorCode.not_found)
    return to_dto(found[0], at or found[1])


async def list_approvals(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID,
    status: ApprovalStatus | None = None,
    limit: int = 50,
    at: datetime | None = None,
) -> list[dto.OwnerApproval]:
    """Решения владельца, новые первыми; статус считается на момент чтения (истёкшие — `expired`)."""
    if isinstance(limit, bool) or not 1 <= limit <= 200:
        raise SwarmError(ErrorCode.validation_error)
    stmt = (
        select(OwnerApproval, func.clock_timestamp())
        .where(OwnerApproval.owner_id == owner_id)
        .order_by(OwnerApproval.created_at.desc(), OwnerApproval.approval_id.desc())
    )
    result = (await session.execute(stmt.execution_options(populate_existing=True))).all()
    items = [to_dto(row, at or now) for row, now in result]
    if status is not None:
        items = [item for item in items if item.status == status]
    return items[:limit]


async def decide(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID,
    approval_id: uuid.UUID,
    expected_revision: int,
    decision: Decision,
    at: datetime | None = None,
) -> OwnerApproval:
    """approve/reject на ожидаемую revision. Повтор того же решения безопасен, обратное — state_conflict."""
    row, now = await _load(session, owner_id, approval_id, at=at)
    status = effective_status(row, now)
    wanted = ApprovalStatus.approved if decision is Decision.approve else ApprovalStatus.rejected
    if status is not ApprovalStatus.pending:
        if status is wanted:
            return row
        raise SwarmError(ErrorCode.state_conflict)
    if row.revision != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(row.revision))
    row.status = wanted.value
    row.decided_at = now
    row.revision += 1
    row.updated_at = func.now()
    await session.flush()
    await session.refresh(row)
    await _emit(session, row, "approval.decided", row.status)
    await decision_history.record(
        session, subject_kind="approval", subject_id=row.approval_id, action=row.status, actor_id=owner_id,
        payload={"action_kind": row.action_kind},
    )
    return row


async def revoke(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID,
    approval_id: uuid.UUID,
    expected_revision: int,
    at: datetime | None = None,
) -> OwnerApproval:
    """Отзыв ещё не израсходованного согласия: после него эффект невозможен."""
    row, now = await _load(session, owner_id, approval_id, at=at)
    status = effective_status(row, now)
    if status is ApprovalStatus.revoked:
        return row
    if status not in (ApprovalStatus.pending, ApprovalStatus.approved):
        raise SwarmError(ErrorCode.state_conflict)
    if row.revision != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(row.revision))
    row.status = ApprovalStatus.revoked.value
    row.decided_at = row.decided_at or now
    row.revision += 1
    row.updated_at = func.now()
    await session.flush()
    await session.refresh(row)
    await _emit(session, row, "approval.revoked", row.status)
    await decision_history.record(
        session, subject_kind="approval", subject_id=row.approval_id, action=row.status, actor_id=owner_id,
        payload={"action_kind": row.action_kind},
    )
    return row


async def consume(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID,
    approval_id: uuid.UUID,
    target: ActionTarget,
    operation_id: uuid.UUID,
    at: datetime | None = None,
) -> OwnerApproval:
    """Расходует согласие под ровно это действие и одну операцию.

    Тот же `operation_id` повторно — прежний результат (один workflow на два callback-а);
    другая операция на уже израсходованное согласие — state_conflict. Нет действующего согласия или оно
    выдано на иное — approval_required, эффекта нет.
    """
    row, now = await _load(session, owner_id, approval_id, at=at)
    if row.status == ApprovalStatus.consumed.value:
        if row.consumed_by_operation_id == operation_id:
            return row
        raise SwarmError(
            ErrorCode.state_conflict, operation_id=str(row.consumed_by_operation_id)
        )
    facts = guards.ApprovalFacts(
        status=effective_status(row, now).value,
        action_kind=row.action_kind,
        target_type=row.target_type,
        target_id=str(row.target_id),
        target_revision=row.target_revision,
        payload_hash=row.payload_hash,
    )
    try:
        guards.require_consumable(facts, target.as_request())
    except GuardViolation as violation:
        raise error_from_guard(violation) from violation
    row.status = ApprovalStatus.consumed.value
    row.consumed_by_operation_id = operation_id
    row.revision += 1
    row.updated_at = func.now()
    await session.flush()
    await session.refresh(row)
    await _emit(session, row, "approval.consumed", row.status)
    return row


async def expire_due(session: AsyncSession, *, at: datetime | None = None) -> int:
    """Фиксирует в строках истёкшие `pending/approved` (для списков и аудита); решения от этого не зависят."""
    now = at or (await session.execute(select(func.clock_timestamp()))).scalar_one()
    rows = (
        await session.execute(
            select(OwnerApproval)
            .where(OwnerApproval.status.in_(_OPEN), OwnerApproval.expires_at <= now)
            .order_by(OwnerApproval.approval_id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    for row in rows:
        row.status = ApprovalStatus.expired.value
        row.revision += 1
        row.updated_at = func.now()
    await session.flush()
    for row in rows:
        await session.refresh(row)
        await _emit(session, row, "approval.expired", row.status)
    return len(rows)
