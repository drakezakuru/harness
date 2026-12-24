"""C04: журнал внешних действий — prepared → dispatched → succeeded|failed|unknown, сверка и повтор.

Каждый реальный вызов — своя попытка (attempt). Намерение фиксируется до сети; после commit
`dispatched` исход при сбое — `unknown`, а не «не отправлено». Бюджет и расход подключаются
крючками `on_dispatch` / `after_finalize` в той же транзакции, сеть под блокировкой не вызывается.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards import operations as guards
from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import assert_no_secrets
from swarmdeck.core.models.core import ExternalOperation, OperationAttempt, SystemControl, Task
from swarmdeck.services import budget, events
from swarmdeck.wire import c04_operation as dto
from swarmdeck.wire.enums import (
    AttemptOutcome,
    AttemptState,
    OperationKind,
    OperationSafety,
    OperationState,
    Sent,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard
from swarmdeck.wire.types import int_to_rev

Hook = Callable[[AsyncSession, ExternalOperation, OperationAttempt], Awaitable[None]]
AuthorityCheck = Callable[[AsyncSession], Awaitable[None]]


@dataclass(frozen=True)
class Prepared:
    operation: ExternalOperation
    attempt: OperationAttempt
    created: bool


@dataclass(frozen=True)
class Finalized:
    operation: ExternalOperation
    attempt: OperationAttempt
    changed: bool


def _guard(check: Callable[..., None], **kwargs: Any) -> None:
    try:
        check(**kwargs)
    except GuardViolation as violation:
        raise error_from_guard(violation) from violation


def _no_secrets(**fields: str | None) -> None:
    _guard(assert_no_secrets, obj={k: v for k, v in fields.items() if v is not None}, rule="B7")


async def _share_system(session: AsyncSession) -> None:
    """Новые эффекты при паузе запрещены; запись исхода уже отправленного — нет."""
    control = await session.get(SystemControl, 1, with_for_update={"read": True}, populate_existing=True)
    if control is None:
        raise SwarmError(ErrorCode.authority_unavailable)
    if control.paused:
        raise SwarmError(ErrorCode.system_paused)


async def _lock(session: AsyncSession, attempt_id: uuid.UUID) -> tuple[ExternalOperation, OperationAttempt]:
    """Порядок C0: бюджетные scopes → операция → попытка (→ резерв в бюджетных функциях)."""
    peek = await session.get(OperationAttempt, attempt_id)
    if peek is None:
        raise SwarmError(ErrorCode.not_found)
    await budget.lock_scopes_for_attempt(session, attempt_id)
    op = await session.get(
        ExternalOperation, peek.operation_id, with_for_update=True, populate_existing=True
    )
    attempt = await session.get(OperationAttempt, attempt_id, with_for_update=True, populate_existing=True)
    assert op is not None and attempt is not None
    return op, attempt


async def _lock_scopes_of(session: AsyncSession, operation_id: uuid.UUID) -> None:
    """Бюджетные scopes последней попытки операции — до блокировки самой операции (порядок C0)."""
    attempt_id = await session.scalar(
        select(OperationAttempt.attempt_id)
        .where(OperationAttempt.operation_id == operation_id)
        .order_by(OperationAttempt.attempt_no.desc())
        .limit(1)
    )
    if attempt_id is not None:
        await budget.lock_scopes_for_attempt(session, attempt_id)


async def _latest_attempt(session: AsyncSession, operation_id: uuid.UUID, *, lock: bool) -> OperationAttempt:
    stmt = (
        select(OperationAttempt)
        .where(OperationAttempt.operation_id == operation_id)
        .order_by(OperationAttempt.attempt_no.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    if lock:
        stmt = stmt.with_for_update()
    return (await session.execute(stmt)).scalar_one()


async def _emit(session: AsyncSession, op: ExternalOperation, attempt: OperationAttempt, event_type: str) -> None:
    if op.task_id is not None:
        # Ordinary task updates and resume's FOR UPDATE must precede this feed lock.
        # NO KEY UPDATE blocks both without serializing unrelated tasks.
        task_id = await session.scalar(
            select(Task.id).where(Task.id == op.task_id).limit(1).with_for_update(key_share=False)
        )
        if task_id is None:
            raise SwarmError(ErrorCode.not_found)
    await events.emit(
        session,
        events.DomainEvent(
            event_type=event_type,
            entity_type="operation",
            entity_id=op.operation_id,
            entity_revision=op.revision,
            correlation_id=uuid.uuid4(),
            task_id=op.task_id,
            run_id=op.origin_run_id,
            payload={
                "kind": op.kind,
                "state": op.state,
                "attempt_id": str(attempt.attempt_id),
                "attempt_no": attempt.attempt_no,
            },
        ),
    )


async def _settle_attempt(
    session: AsyncSession, op: ExternalOperation, attempt: OperationAttempt, *, hook: Hook | None
) -> None:
    op.revision += 1
    op.updated_at = func.now()
    await session.flush()
    if hook is not None:
        await hook(session, op, attempt)
    await session.refresh(op)
    await session.refresh(attempt)


async def prepare(
    session: AsyncSession,
    *,
    kind: OperationKind,
    safety: OperationSafety,
    logical_action_key: str,
    arguments_hash: str,
    task_id: uuid.UUID | None = None,
    workflow_scope: str | None = None,
    origin_run_id: uuid.UUID | None = None,
    approval_id: uuid.UUID | None = None,
    source_revision: int | None = None,
    remote_idempotency_key: str | None = None,
) -> Prepared:
    """Устойчивое намерение до отправки. Тот же logical_action_key — та же операция (повтор безопасен)."""
    if task_id is None and workflow_scope is None:
        raise SwarmError(ErrorCode.validation_error)
    operation_id = uuid.uuid4()
    insert = pg_insert(ExternalOperation).values(
        operation_id=operation_id,
        task_id=task_id,
        origin_run_id=origin_run_id,
        workflow_scope=workflow_scope,
        approval_id=approval_id,
        logical_action_key=logical_action_key,
        kind=kind.value,
        safety=safety.value,
        arguments_hash=arguments_hash,
        source_revision=source_revision,
        state=OperationState.prepared.value,
        remote_idempotency_key=remote_idempotency_key,
    )
    if task_id is not None:
        target = {"index_elements": [ExternalOperation.task_id, ExternalOperation.logical_action_key],
                  "index_where": ExternalOperation.task_id.is_not(None)}
        scope_filter = ExternalOperation.task_id == task_id
    else:
        target = {"index_elements": [ExternalOperation.workflow_scope, ExternalOperation.logical_action_key],
                  "index_where": ExternalOperation.task_id.is_(None)}
        scope_filter = ExternalOperation.workflow_scope == workflow_scope
    inserted = (
        await session.execute(
            insert.on_conflict_do_nothing(**target).returning(ExternalOperation.operation_id)
        )
    ).first()
    if inserted is None:
        existing = (
            await session.execute(
                select(ExternalOperation)
                .where(scope_filter, ExternalOperation.logical_action_key == logical_action_key)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        if existing.arguments_hash != arguments_hash:
            raise SwarmError(ErrorCode.idempotency_conflict)  # тот же ключ, другие аргументы
        return Prepared(existing, await _latest_attempt(session, existing.operation_id, lock=False), False)

    attempt = OperationAttempt(
        attempt_id=uuid.uuid4(),
        operation_id=operation_id,
        attempt_no=1,
        run_id=origin_run_id,
        state=AttemptState.prepared.value,
        sent=Sent.no.value,
    )
    session.add(attempt)
    await session.flush()
    op = await session.get(ExternalOperation, operation_id, populate_existing=True)
    assert op is not None
    await session.refresh(attempt)
    return Prepared(op, attempt, True)


async def dispatch(
    session: AsyncSession,
    attempt_id: uuid.UUID,
    *,
    expected_revision: int,
    paid: bool = False,
    price_known: bool = True,
    free_confirmed: bool = False,
    authority_check: AuthorityCheck | None = None,
    on_dispatch: Hook | None = None,
) -> Prepared:
    """prepared → dispatched: после commit эффект разрешён. Сеть вызывается ПОСЛЕ этой транзакции."""
    await _share_system(session)
    op, attempt = await _lock(session, attempt_id)
    if op.revision != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(op.revision))
    if op.state != OperationState.prepared.value or attempt.state != AttemptState.prepared.value:
        raise SwarmError(ErrorCode.state_conflict)
    _guard(
        guards.forbid_paid_dispatch_without_reservation,
        paid=paid,
        reservation_id=attempt.reservation_id,
    )
    if authority_check is not None:
        await authority_check(session)

    if paid or attempt.reservation_id is not None:
        # резерв проверяется и переводится held → dispatched там же, где меняется состояние попытки
        await budget.mark_attempt_dispatched(
            session, attempt_id, paid=paid, price_known=price_known, free_confirmed=free_confirmed
        )
    else:
        attempt.state = AttemptState.dispatched.value
        attempt.sent = Sent.unknown.value  # после commit эффект возможен в любой момент
    op.state = OperationState.dispatched.value
    op.dispatched_at = func.now()
    await _settle_attempt(session, op, attempt, hook=on_dispatch)
    await _emit(session, op, attempt, "operation.dispatched")
    return Prepared(op, attempt, False)


def _finish(attempt: OperationAttempt, outcome: AttemptOutcome, sent: Sent) -> None:
    attempt.state = AttemptState.final.value
    attempt.outcome = outcome.value
    attempt.sent = sent.value
    attempt.finished_at = func.now()


async def finalize_success(
    session: AsyncSession,
    attempt_id: uuid.UUID,
    *,
    evidence_id: uuid.UUID | None = None,
    result_artifact_id: uuid.UUID | None = None,
    provider_request_ref: str | None = None,
    remote_ref: str | None = None,
    after_finalize: Hook | None = None,
) -> Finalized:
    """dispatched → succeeded. Повтор того же итога — без эффекта (два финализатора = один attempt_final)."""
    _no_secrets(provider_request_ref=provider_request_ref, remote_ref=remote_ref)
    op, attempt = await _lock(session, attempt_id)
    if attempt.state == AttemptState.final.value:
        if attempt.outcome == AttemptOutcome.success.value and op.state == OperationState.succeeded.value:
            return Finalized(op, attempt, False)
        raise SwarmError(ErrorCode.state_conflict)
    if op.state != OperationState.dispatched.value:
        raise SwarmError(ErrorCode.state_conflict)

    _finish(attempt, AttemptOutcome.success, Sent.yes)
    attempt.provider_request_ref = provider_request_ref
    op.state = OperationState.succeeded.value
    op.outcome_evidence_id = evidence_id
    op.result_artifact_id = result_artifact_id
    op.remote_ref = remote_ref
    op.settled_at = func.now()
    await _settle_attempt(session, op, attempt, hook=after_finalize)
    await _emit(session, op, attempt, "operation.succeeded")
    return Finalized(op, attempt, True)


async def finalize_failure(
    session: AsyncSession,
    attempt_id: uuid.UUID,
    *,
    evidence_id: uuid.UUID | None,
    sent: Sent,
    after_finalize: Hook | None = None,
) -> Finalized:
    """→ failed только с доказательством: отказ сервиса (sent=yes) или доказанная неотправка (sent=no).

    prepared допускает лишь sent=no; dispatched с неясной отправкой — это `mark_unknown`, не failed.
    """
    _guard(guards.require_failure_evidence, evidence_id=evidence_id)
    op, attempt = await _lock(session, attempt_id)
    if attempt.state == AttemptState.final.value:
        if attempt.outcome == AttemptOutcome.error.value and op.state == OperationState.failed.value:
            return Finalized(op, attempt, False)
        raise SwarmError(ErrorCode.state_conflict)
    if sent is Sent.unknown:
        raise SwarmError(ErrorCode.validation_error)
    prepared = op.state == OperationState.prepared.value
    if not (prepared and sent is Sent.no) and not (
        op.state == OperationState.dispatched.value and sent is Sent.yes
    ):
        raise SwarmError(ErrorCode.state_conflict)

    _finish(attempt, AttemptOutcome.error, sent)
    op.state = OperationState.failed.value
    op.outcome_evidence_id = evidence_id
    op.settled_at = func.now()
    await _settle_attempt(session, op, attempt, hook=after_finalize)
    await _emit(session, op, attempt, "operation.failed")
    return Finalized(op, attempt, True)


async def mark_unknown(
    session: AsyncSession,
    attempt_id: uuid.UUID,
    *,
    reason: str,
    reconcile_after: timedelta = timedelta(minutes=5),
    after_finalize: Hook | None = None,
) -> Finalized:
    """dispatched → unknown (таймаут, обрыв, отмена с неясным исходом). Деньги остаются в неопределённости."""
    _no_secrets(unknown_reason=reason)
    op, attempt = await _lock(session, attempt_id)
    if op.state == OperationState.unknown.value and attempt.outcome == AttemptOutcome.unknown.value:
        return Finalized(op, attempt, False)
    if op.state != OperationState.dispatched.value:
        raise SwarmError(ErrorCode.state_conflict)

    _finish(attempt, AttemptOutcome.unknown, Sent.unknown)
    op.state = OperationState.unknown.value
    op.unknown_reason = reason
    op.reconciliation_due_at = func.now() + reconcile_after
    await _settle_attempt(session, op, attempt, hook=after_finalize)
    await _emit(session, op, attempt, "operation.unknown")
    return Finalized(op, attempt, True)


async def reconcile(
    session: AsyncSession,
    operation_id: uuid.UUID,
    *,
    outcome: OperationState,
    evidence_id: uuid.UUID | None,
    result_artifact_id: uuid.UUID | None = None,
    after_finalize: Hook | None = None,
) -> Finalized:
    """unknown → succeeded|failed только по проверяемому доказательству; таймаут им не является."""
    _guard(guards.require_reconcile_evidence, evidence_id=evidence_id)
    if outcome not in (OperationState.succeeded, OperationState.failed):
        raise SwarmError(ErrorCode.validation_error)
    await _lock_scopes_of(session, operation_id)
    op = await session.get(ExternalOperation, operation_id, with_for_update=True, populate_existing=True)
    if op is None:
        raise SwarmError(ErrorCode.not_found)
    attempt = await _latest_attempt(session, operation_id, lock=True)
    if op.state == outcome.value and op.outcome_evidence_id == evidence_id:
        return Finalized(op, attempt, False)
    if op.state != OperationState.unknown.value:
        raise SwarmError(ErrorCode.state_conflict)

    op.state = outcome.value
    op.outcome_evidence_id = evidence_id
    op.result_artifact_id = result_artifact_id
    op.settled_at = func.now()
    await _settle_attempt(session, op, attempt, hook=after_finalize)
    await _emit(session, op, attempt, f"operation.{outcome.value}")
    return Finalized(op, attempt, True)


async def retry(
    session: AsyncSession,
    operation_id: uuid.UUID,
    *,
    expected_revision: int,
    provider_window_ok: bool = False,
) -> Prepared:
    """Новая попытка той же операции (новый резерв берётся при её допуске). Слепой повтор запрещён."""
    await _share_system(session)
    await _lock_scopes_of(session, operation_id)
    op = await session.get(ExternalOperation, operation_id, with_for_update=True, populate_existing=True)
    if op is None:
        raise SwarmError(ErrorCode.not_found)
    if op.revision != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(op.revision))
    latest = await _latest_attempt(session, operation_id, lock=True)
    if op.state == OperationState.succeeded.value or latest.state != AttemptState.final.value:
        raise SwarmError(ErrorCode.state_conflict)
    _guard(
        guards.forbid_blind_retry,
        safety=op.safety,
        state=op.state,
        provider_window_ok=provider_window_ok,
    )

    attempt = OperationAttempt(
        attempt_id=uuid.uuid4(),
        operation_id=operation_id,
        attempt_no=latest.attempt_no + 1,
        run_id=op.origin_run_id,
        state=AttemptState.prepared.value,
        sent=Sent.no.value,
    )
    session.add(attempt)
    op.state = OperationState.prepared.value
    op.revision += 1
    op.updated_at = func.now()
    await session.flush()
    await session.refresh(op)
    await session.refresh(attempt)
    await _emit(session, op, attempt, "operation.retry_prepared")
    return Prepared(op, attempt, True)


def _opt(value: Any) -> str | None:
    return None if value is None else str(value)


def to_dto(op: ExternalOperation, attempts: list[OperationAttempt]) -> dto.ExternalOperation:
    """Read-DTO: remote_idempotency_key и remote_ref внутренние и наружу не выдаются."""
    return dto.ExternalOperation(
        operation_id=str(op.operation_id),
        revision=int_to_rev(op.revision),
        task_id=_opt(op.task_id),
        origin_run_id=_opt(op.origin_run_id),
        approval_id=_opt(op.approval_id),
        result_artifact_id=_opt(op.result_artifact_id),
        logical_action_key=op.logical_action_key,
        kind=OperationKind(op.kind),
        safety=OperationSafety(op.safety),
        arguments_hash=op.arguments_hash,
        source_revision=None if op.source_revision is None else int_to_rev(op.source_revision),
        state=OperationState(op.state),
        outcome_evidence_id=_opt(op.outcome_evidence_id),
        unknown_reason=op.unknown_reason,
        attempt_ids=[str(a.attempt_id) for a in sorted(attempts, key=lambda a: a.attempt_no)],
    )


async def get_operation(session: AsyncSession, operation_id: uuid.UUID) -> dto.ExternalOperation | None:
    op = await session.get(ExternalOperation, operation_id, populate_existing=True)
    if op is None:
        return None
    attempts = (
        await session.execute(
            select(OperationAttempt)
            .where(OperationAttempt.operation_id == operation_id)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    return to_dto(op, list(attempts))
