"""C15: СТОП ВСЁ — барьер остановки с подтверждениями участников (→ 16).

Эпоха и hold фиксируются до прекращения допуска (в той же транзакции, что и пауза системы); «остановлено»
решает только `dontdo.guards.stop.barrier_state` по подтверждениям на эту эпоху. Два одновременных
запроса к активному барьеру возвращают его, а не заводят новую эпоху. Сеть под блокировкой не вызывается.
Порядок блокировок: system_control → барьер → задачи (как в Wire C0).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards import stop as guards
from dontdo.guards.base import GuardViolation
from swarmdeck.core.models.core import ExternalOperation, SystemControl
from swarmdeck.core.models.stop import StopAck, StopBarrier, StopParticipant
from swarmdeck.services import events, readiness, system
from swarmdeck.services.tasks import _db_now, _lock_control, database_errors
from swarmdeck.wire import c15_system as dto
from swarmdeck.wire.c02_task import Hold
from swarmdeck.wire.c15_system import AckState, BarrierState, StopReason
from swarmdeck.wire.c16_backup import RESTORE_REASON
from swarmdeck.wire.enums import HoldKind
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError, error_from_guard
from swarmdeck.wire.types import format_time, int_to_rev

ACK_DEADLINE = timedelta(seconds=30)  # после него без подтверждений барьер degraded; цель по времени — <5 с
_STATE_EVENTS = {
    guards.REQUESTED: "system.stop_requested",
    guards.IN_PROGRESS: "system.stop_in_progress",
    guards.STOPPED: "system.stopped",
    guards.DEGRADED: "system.degraded",
}
_REASON_TEXT = {
    StopReason.owner_stop: "СТОП ВСЁ: решение владельца",
    StopReason.autostop_cost: "Автостоп: расход",
    StopReason.autostop_policy: "Автостоп: нарушение политики",
    StopReason.authority_loss: "СТОП: потеряны полномочия",
}


def _opt_time(value: datetime | None) -> str | None:
    return None if value is None else format_time(value)


async def _acks(session: AsyncSession, barrier_id: uuid.UUID) -> list[StopAck]:
    rows = await session.scalars(
        select(StopAck)
        .where(StopAck.barrier_id == barrier_id)
        .order_by(StopAck.participant)
        .execution_options(populate_existing=True)
    )
    return list(rows)


def _ack_states(acks: list[StopAck], stop_epoch: int) -> dict[str, str]:
    return {a.participant: a.state for a in acks if a.stop_epoch == stop_epoch}


def _effective_state(barrier: StopBarrier, acks: list[StopAck], now: datetime) -> str:
    return guards.barrier_state(
        barrier.required_participants,
        _ack_states(acks, barrier.stop_epoch),
        past_deadline=now >= barrier.deadline_at,
    )


def _barrier_dto(barrier: StopBarrier, acks: list[StopAck], *, state: str | None = None) -> dto.StopBarrier:
    return dto.StopBarrier(
        barrier_id=str(barrier.barrier_id),
        revision=int_to_rev(barrier.revision),
        stop_epoch=int_to_rev(barrier.stop_epoch),
        restore_epoch=int_to_rev(barrier.restore_epoch),
        reason=StopReason(barrier.reason),
        state=BarrierState(state or barrier.state),
        requested_at=format_time(barrier.requested_at),
        completed_at=_opt_time(barrier.completed_at),
        required_participants=list(barrier.required_participants),
        acks=[
            dto.StopAck(
                participant=a.participant,
                stop_epoch=int_to_rev(a.stop_epoch),
                state=AckState(a.state),
                pending_refs=[str(r) for r in a.pending_refs],
                acknowledged_at=format_time(a.acknowledged_at),
            )
            for a in acks
        ],
        system_hold_id=str(barrier.system_hold_id),
    )


async def _emit(session: AsyncSession, barrier: StopBarrier, event_type: str) -> None:
    await events.emit(
        session,
        events.DomainEvent(
            event_type=event_type,
            entity_type="stop_barrier",
            entity_id=barrier.barrier_id,
            entity_revision=barrier.revision,
            correlation_id=uuid.uuid4(),
            payload={"state": barrier.state, "stop_epoch": str(barrier.stop_epoch)},
        ),
    )


async def _active_barrier(session: AsyncSession, *, lock: bool) -> StopBarrier | None:
    stmt = (
        select(StopBarrier)
        .where(StopBarrier.resumed_at.is_(None))
        .execution_options(populate_existing=True)
    )
    if lock:
        stmt = stmt.with_for_update()
    return (await session.scalars(stmt)).first()


async def _settle(session: AsyncSession, barrier: StopBarrier, now: datetime) -> list[StopAck]:
    """Приводит сохранённое состояние барьера в соответствие с подтверждениями (под блокировкой барьера)."""
    acks = await _acks(session, barrier.barrier_id)
    state = _effective_state(barrier, acks, now)
    if state != barrier.state:
        barrier.state = state
        barrier.completed_at = now if state in (guards.STOPPED, guards.DEGRADED) else None
        barrier.revision += 1
        await session.flush()
        await _emit(session, barrier, _STATE_EVENTS[state])
    return acks


@database_errors
async def configure_participant(
    session: AsyncSession, name: str, *, required: bool | None = None, configured: bool | None = None
) -> None:
    """Служебная настройка реестра; обязательных участников нельзя «выключить ради pass» тихо — только явно."""
    row = await session.get(StopParticipant, name, with_for_update=True)
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    if required is not None:
        row.required = required
    if configured is not None:
        row.configured = configured
    row.updated_at = func.now()
    await session.flush()


@database_errors
async def request_stop(
    session: AsyncSession,
    *,
    reason: StopReason = StopReason.owner_stop,
    deadline: timedelta = ACK_DEADLINE,
) -> tuple[dto.StopBarrier, bool]:
    """СТОП: пауза системы + эпоха + барьер. Возвращает (барьер, создан_ли_сейчас)."""
    control = await _lock_control(session, update=True)
    active = await _active_barrier(session, lock=True)
    if active is not None:
        now = await _db_now(session)
        acks = await _settle(session, active, now)
        return _barrier_dto(active, acks), False
    if control.paused:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(control.revision))

    await system.pause_system(
        session, expected_revision=int_to_rev(control.revision), reason=_REASON_TEXT[reason]
    )
    now = await _db_now(session)
    participants = list(
        await session.scalars(select(StopParticipant).order_by(StopParticipant.name))
    )
    barrier = StopBarrier(
        barrier_id=uuid.uuid4(),
        stop_epoch=control.stop_epoch,
        restore_epoch=control.restore_epoch,
        reason=reason.value,
        state=guards.REQUESTED,
        requested_at=now,
        deadline_at=now + deadline,
        required_participants=[p.name for p in participants if p.required],
        system_hold_id=uuid.uuid4(),
    )
    session.add(barrier)
    await session.flush()
    for participant in participants:
        if participant.required and not participant.configured:
            # не настроенный обязательный участник подтвердить не может: честный degraded, а не пропуск
            session.add(
                StopAck(
                    barrier_id=barrier.barrier_id,
                    participant=participant.name,
                    stop_epoch=barrier.stop_epoch,
                    state=AckState.degraded.value,
                    pending_refs=[],
                    acknowledged_at=now,
                )
            )
    await session.flush()
    await _emit(session, barrier, "system.stop_requested")
    acks = await _settle(session, barrier, now)
    await session.refresh(barrier)
    return _barrier_dto(barrier, acks), True


@database_errors
async def acknowledge(
    session: AsyncSession,
    *,
    participant: str,
    barrier_id: uuid.UUID,
    stop_epoch: int,
    state: AckState,
    pending_refs: list[uuid.UUID],
) -> dto.StopBarrier:
    """Подтверждение участника на эпоху барьера; устаревшая эпоха и чужой участник отклоняются. `stopped` с незавершённой
    работой (`pending_refs`) — противоречие: так участник мог бы закрыть барьер, оставив запуски живыми."""
    if state is AckState.stopped and pending_refs:
        raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="pending_refs", code="stopped_with_pending")])
    await _lock_control(session)
    barrier = await session.get(
        StopBarrier, barrier_id, with_for_update=True, populate_existing=True
    )
    if barrier is None:
        raise SwarmError(ErrorCode.not_found)
    registered = await session.get(StopParticipant, participant)
    if registered is None:
        raise SwarmError(ErrorCode.forbidden)
    if registered.required and not registered.configured:
        raise SwarmError(ErrorCode.state_conflict)  # ненастроенный обязательный участник подтвердить не может: его честный `degraded` не подменяют
    if barrier.resumed_at is not None or stop_epoch != barrier.stop_epoch:
        raise SwarmError(ErrorCode.state_conflict)
    existing = await session.get(
        StopAck, (barrier_id, participant), with_for_update=True, populate_existing=True
    )
    now = await _db_now(session)
    if existing is None:
        session.add(
            StopAck(
                barrier_id=barrier_id,
                participant=participant,
                stop_epoch=stop_epoch,
                state=state.value,
                pending_refs=sorted(pending_refs),
                acknowledged_at=now,
            )
        )
    else:
        existing.state = state.value
        existing.pending_refs = sorted(pending_refs)
        existing.acknowledged_at = now
    await session.flush()
    await _emit_ack(session, barrier, participant, state)  # причина раньше следствия (смены состояния)
    acks = await _settle(session, barrier, now)
    return _barrier_dto(barrier, acks)


async def _emit_ack(session: AsyncSession, barrier: StopBarrier, participant: str, state: AckState) -> None:
    await events.emit(
        session,
        events.DomainEvent(
            event_type="system.stop_ack",
            entity_type="stop_barrier",
            entity_id=barrier.barrier_id,
            entity_revision=barrier.revision,
            correlation_id=uuid.uuid4(),
            payload={"participant": participant, "state": state.value},
        ),
    )


@database_errors
async def reap_expired(session: AsyncSession) -> int:
    """Фиксирует degraded по истёкшему сроку подтверждений (для фонового воркера); возвращает 0/1."""
    await _lock_control(session)
    barrier = await _active_barrier(session, lock=True)
    if barrier is None:
        return 0
    before = barrier.state
    await _settle(session, barrier, await _db_now(session))
    return int(barrier.state != before)


def _holds(control: SystemControl, barrier: StopBarrier | None) -> list[Hold]:
    holds: list[Hold] = []
    if control.paused:
        holds.append(
            Hold(
                hold_id=str(barrier.system_hold_id if barrier else uuid.uuid4()),
                kind=HoldKind.system,
                reason=control.pause_reason or "пауза системы",
                created_at=format_time(barrier.requested_at if barrier else control.updated_at),
                stop_epoch=int_to_rev(control.stop_epoch),
            )
        )
    if control.restore_id is not None:
        holds.append(
            Hold(
                hold_id=str(control.restore_id),
                kind=HoldKind.restore,
                reason="восстановление из резервной копии",
                created_at=format_time(control.updated_at),
                stop_epoch=None,
            )
        )
    return holds


@database_errors
async def get_system_snapshot(session: AsyncSession) -> dto.SystemSnapshot:
    """Только чтение: состояние барьера считается по подтверждениям и сроку, запись не выполняется."""
    control = await session.get(SystemControl, 1, populate_existing=True)
    if control is None:
        raise SwarmError(ErrorCode.authority_unavailable)
    barrier = await _active_barrier(session, lock=False)
    view = None
    if barrier is not None:
        now = await _db_now(session)
        acks = await _acks(session, barrier.barrier_id)
        view = _barrier_dto(barrier, acks, state=_effective_state(barrier, acks, now))
    readiness_status = await readiness.evaluate(session)
    return dto.SystemSnapshot(
        system_id=str(control.system_id),
        revision=int_to_rev(control.revision),
        paused=control.paused,
        dispatch_ready=control.dispatch_ready and readiness_status.valid,
        stop_epoch=int_to_rev(control.stop_epoch),
        restore_epoch=int_to_rev(control.restore_epoch),
        stop_barrier=view,
        holds=_holds(control, barrier),
        readiness_id=(
            readiness_status.readiness.readiness_id
            if readiness_status.valid and readiness_status.readiness is not None
            else None
        ),
    )


@database_errors
async def resume(
    session: AsyncSession, *, barrier_id: uuid.UUID, expected_revision: str
) -> dto.SystemSnapshot:
    """Снять СТОП: только подтверждённый `stopped`, свежий readiness и ревизия системы без изменений."""
    control = await _lock_control(session, update=True)
    if int_to_rev(control.revision) != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(control.revision))
    barrier = await session.get(
        StopBarrier, barrier_id, with_for_update=True, populate_existing=True
    )
    if barrier is None:
        raise SwarmError(ErrorCode.not_found)
    if barrier.resumed_at is not None:
        raise SwarmError(ErrorCode.state_conflict)
    now = await _db_now(session)
    await _settle(session, barrier, now)
    try:
        guards.require_resumable(barrier.state)
    except GuardViolation as violation:
        raise error_from_guard(violation) from violation
    if not control.dispatch_ready or not (await readiness.evaluate(session)).valid:
        raise SwarmError(ErrorCode.network_not_ready)  # без свежего readiness новые эффекты запрещены
    await system.resume_system(session, expected_revision=int_to_rev(control.revision))
    barrier.resumed_at = now
    barrier.revision += 1
    await session.flush()
    await _emit(session, barrier, "system.stop_released")
    return await get_system_snapshot(session)


@database_errors
async def resume_restore(session: AsyncSession, *, restore_id: uuid.UUID, expected_revision: str) -> dto.SystemSnapshot:
    """Снять карантин восстановления: решение владельца после сверки, отдельное от снятия СТОП.

    Условия: это текущее восстановление, неоднозначных внешних действий нет (`dispatched`/`unknown` сверены — повтора вслепую нет),
    сеть готова. Пауза снимается, только если её причина — само восстановление (иной СТОП остаётся)."""
    control = await _lock_control(session, update=True)
    if int_to_rev(control.revision) != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(control.revision))
    if control.restore_id is None or control.restore_id != restore_id:
        raise SwarmError(ErrorCode.not_found)
    ambiguous = await session.scalar(
        select(func.count()).select_from(ExternalOperation).where(ExternalOperation.state.in_(("dispatched", "unknown")))
    )
    if ambiguous:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(control.revision))
    if not control.dispatch_ready or not (await readiness.evaluate(session)).valid:
        raise SwarmError(ErrorCode.network_not_ready)
    only_restore_pause = control.paused and control.pause_reason == RESTORE_REASON
    control.restore_id = None
    # holds `restore`, поставленные при восстановлении каждой нетерминальной задаче, снимаются вместе с карантином:
    # иначе задачи остались бы на паузе навсегда (`resume_task` такие holds не снимает). Чужие holds (владельца, СТОП) остаются.
    await session.execute(text("DELETE FROM task_holds WHERE kind = 'restore'"))
    await session.execute(text(
        "UPDATE tasks SET state = resume_state, resume_state = NULL, revision = revision + 1, updated_at = now() "
        "WHERE state = 'paused' AND NOT EXISTS (SELECT 1 FROM task_holds h WHERE h.task_id = tasks.id)"))
    if only_restore_pause:
        await system.resume_system(session, expected_revision=int_to_rev(control.revision))
    else:
        control.revision += 1
        control.updated_at = await _db_now(session)
        await session.flush()
    return await get_system_snapshot(session)
