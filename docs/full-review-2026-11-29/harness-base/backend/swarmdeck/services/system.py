"""Системные admission gates и точечные system holds (C15 foundation)."""

from __future__ import annotations

import uuid
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.core import SystemControl, Task, TaskHold
from swarmdeck.services import events
from swarmdeck.services.tasks import (
    _check_system_revision,
    _db_now,
    _emit_task,
    _hold_dto,
    _invalid,
    _lock_control,
    _lock_task_tree,
    _pause_locked,
    _resume_after_hold_change,
    _revoke_task_runs,
    _snapshot,
    _text,
    _uuid,
    database_errors,
)
from swarmdeck.wire.c01_lease import SystemControlSnapshot
from swarmdeck.wire.c02_task import TaskPauseResult, TaskSnapshot
from swarmdeck.wire.enums import TERMINAL_TASK_STATES, HoldKind, TaskState
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time, int_to_rev, rev_to_int


def _snapshot_control(control: SystemControl) -> SystemControlSnapshot:
    return SystemControlSnapshot(
        paused=control.paused,
        pause_reason=control.pause_reason,
        stop_epoch=int_to_rev(control.stop_epoch),
        restore_epoch=int_to_rev(control.restore_epoch),
        restore_id=None if control.restore_id is None else str(control.restore_id),
        dispatch_ready=control.dispatch_ready,
        revision=int_to_rev(control.revision),
        updated_at=format_time(control.updated_at),
    )


async def _emit_system(session: AsyncSession, event_type: str, control: SystemControl) -> None:
    await events.emit(
        session,
        events.DomainEvent(
            event_type=event_type,
            entity_type="system_control",
            entity_id=uuid.UUID(int=control.id),
            entity_revision=control.revision,
            correlation_id=uuid.uuid4(),
            payload={
                "paused": control.paused,
                "stop_epoch": int_to_rev(control.stop_epoch),
                "dispatch_ready": control.dispatch_ready,
            },
        ),
    )


@database_errors
async def get_system_control(session: AsyncSession) -> SystemControlSnapshot:
    return _snapshot_control(await _lock_control(session))


@database_errors
async def pause_system(
    session: AsyncSession, *, expected_revision: str, reason: str
) -> SystemControlSnapshot:
    control = await _lock_control(session, update=True)
    _check_system_revision(control, expected_revision)
    if control.paused:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(control.revision))
    pause_reason = _text(reason)
    now = await _db_now(session)
    control.paused = True
    control.pause_reason = pause_reason
    control.stop_epoch += 1
    control.revision += 1
    control.updated_at = now

    roots = set(
        (
            await session.scalars(
                select(Task.root_id)
                .where(Task.state.notin_([state.value for state in TERMINAL_TASK_STATES]))
                .distinct()
                .order_by(Task.root_id)
            )
        ).all()
    )
    if roots:
        root_rows = (
            await session.scalars(
                select(Task)
                .where(Task.id.in_(roots))
                .order_by(Task.id)
                .execution_options(populate_existing=True)
                .with_for_update()
            )
        ).all()
        root_map = {root.id: root for root in root_rows}
        rows = (
            await session.scalars(
                select(Task)
                .where(
                    Task.root_id.in_(roots),
                    Task.state.notin_([state.value for state in TERMINAL_TASK_STATES]),
                )
                .order_by(Task.id)
                .execution_options(populate_existing=True)
                .with_for_update()
            )
        ).all()
        if any(task.root_id not in root_map for task in rows):
            raise SwarmError(ErrorCode.authority_unavailable)
        await _revoke_task_runs(session, rows, now=now)
        for task in rows:
            old_state = task.state
            if task.state != TaskState.paused.value:
                task.resume_state = (
                    TaskState.waiting.value
                    if task.state == TaskState.waiting.value
                    else TaskState.queued.value
                )
                task.state = TaskState.paused.value
            hold = TaskHold(
                hold_id=uuid.uuid4(),
                task_id=task.id,
                kind=HoldKind.system.value,
                reason=pause_reason,
                stop_epoch=control.stop_epoch,
                created_at=now,
            )
            session.add(hold)
            task.revision += 1
            task.updated_at = now
            if old_state != TaskState.paused.value:
                await _emit_task(
                    session,
                    "task.state_changed",
                    task,
                    payload={"from": old_state, "to": TaskState.paused.value, "reason": "system"},
                )
            await _emit_task(
                session,
                "task.hold_added",
                task,
                payload={"hold_id": str(hold.hold_id), "kind": HoldKind.system.value},
            )
    await _emit_system(session, "system.paused", control)
    await session.flush()
    return _snapshot_control(control)


@database_errors
async def resume_system(
    session: AsyncSession, *, expected_revision: str
) -> SystemControlSnapshot:
    control = await _lock_control(session, update=True)
    _check_system_revision(control, expected_revision)
    if not control.paused:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(control.revision))
    stop_epoch = control.stop_epoch
    hold_task_ids = set(
        (
            await session.scalars(
                select(TaskHold.task_id)
                .where(
                    TaskHold.kind == HoldKind.system.value,
                    TaskHold.stop_epoch <= stop_epoch,
                )
                .distinct()
                .order_by(TaskHold.task_id)
            )
        ).all()
    )
    control.paused = False
    control.pause_reason = None
    control.revision += 1
    control.updated_at = await _db_now(session)
    locked_tasks: dict[uuid.UUID, Task] = {}
    if hold_task_ids:
        seeds = (
            await session.execute(
                select(Task.id, Task.root_id).where(Task.id.in_(hold_task_ids))
            )
        ).all()
        root_ids = {row.root_id for row in seeds}
        roots = (
            await session.scalars(
                select(Task)
                .where(Task.id.in_(root_ids))
                .order_by(Task.id)
                .execution_options(populate_existing=True)
                .with_for_update()
            )
        ).all()
        roots_by_id = {row.id: row for row in roots}
        if roots_by_id.keys() != root_ids:
            raise SwarmError(ErrorCode.authority_unavailable)
        locked_rows = (
            await session.scalars(
                select(Task)
                .where(Task.id.in_(hold_task_ids))
                .order_by(Task.id)
                .execution_options(populate_existing=True)
                .with_for_update()
            )
        ).all()
        locked_tasks = {row.id: row for row in locked_rows}
        if locked_tasks.keys() != hold_task_ids or any(
            row.root_id not in roots_by_id for row in locked_rows
        ):
            raise SwarmError(ErrorCode.authority_unavailable)
        holds = (
            await session.scalars(
                select(TaskHold)
                .where(
                    TaskHold.task_id.in_(hold_task_ids),
                    TaskHold.kind == HoldKind.system.value,
                    TaskHold.stop_epoch <= stop_epoch,
                )
                .order_by(TaskHold.task_id, TaskHold.hold_id)
            )
        ).all()
        grouped: dict[uuid.UUID, list[TaskHold]] = defaultdict(list)
        for hold in holds:
            grouped[hold.task_id].append(hold)
            await session.delete(hold)
        await session.flush()
        now = await _db_now(session)
        for task_id in sorted(grouped):
            task = locked_tasks[task_id]
            old_state = task.state
            for hold in grouped[task_id]:
                await _emit_task(
                    session,
                    "task.hold_removed",
                    task,
                    payload={"hold_id": str(hold.hold_id), "kind": HoldKind.system.value},
                )
            changed_state = await _resume_after_hold_change(session, control, task, now=now)
            task.revision += 1
            task.updated_at = now
            if changed_state:
                await _emit_task(
                    session,
                    "task.state_changed",
                    task,
                    payload={"from": old_state, "to": task.state, "reason": "system_resume"},
                )
    await _emit_system(session, "system.resumed", control)
    await session.flush()
    return _snapshot_control(control)


@database_errors
async def bump_stop_epoch(
    session: AsyncSession, *, expected_revision: str
) -> SystemControlSnapshot:
    control = await _lock_control(session, update=True)
    _check_system_revision(control, expected_revision)
    control.stop_epoch += 1
    control.revision += 1
    control.updated_at = await _db_now(session)
    await _emit_system(session, "system.stop_epoch_changed", control)
    await session.flush()
    return _snapshot_control(control)


@database_errors
async def set_dispatch_ready(
    session: AsyncSession, *, expected_revision: str, ready: bool
) -> SystemControlSnapshot:
    if type(ready) is not bool:
        raise _invalid()
    control = await _lock_control(session, update=True)
    _check_system_revision(control, expected_revision)
    if control.dispatch_ready != ready:
        control.dispatch_ready = ready
        control.revision += 1
        control.updated_at = await _db_now(session)
        await _emit_system(session, "system.dispatch_readiness_changed", control)
    await session.flush()
    return _snapshot_control(control)


@database_errors
async def add_system_hold(
    session: AsyncSession,
    task_id: uuid.UUID | str,
    *,
    expected_revision: str,
    reason: str,
    stop_epoch: str | None = None,
) -> TaskPauseResult:
    control = await _lock_control(session)
    if stop_epoch is not None:
        try:
            requested_epoch = rev_to_int(stop_epoch)
        except (TypeError, ValueError) as exc:
            raise _invalid() from exc
        if requested_epoch != control.stop_epoch:
            raise SwarmError(ErrorCode.state_conflict)
    task_uuid = _uuid(task_id)
    root, rows = await _lock_task_tree(session, task_uuid)
    task = rows[task_uuid]
    from swarmdeck.services.tasks import _check_revision

    _check_revision(task, expected_revision)
    hold_reason = _text(reason)
    now = await _db_now(session)
    hold_row = await _pause_locked(
        session,
        control,
        task,
        hold_id=uuid.uuid4(),
        kind=HoldKind.system,
        reason=hold_reason,
        stop_epoch=control.stop_epoch,
        now=now,
    )
    await _emit_task(
        session,
        "task.hold_added",
        task,
        payload={"hold_id": str(hold_row.hold_id), "kind": HoldKind.system.value},
    )
    await session.flush()
    return TaskPauseResult(hold=_hold_dto(hold_row), task=await _snapshot(session, task))


@database_errors
async def remove_system_hold(
    session: AsyncSession,
    task_id: uuid.UUID | str,
    *,
    expected_revision: str,
    hold_id: uuid.UUID | str,
    stop_epoch: str,
) -> TaskSnapshot:
    control = await _lock_control(session)
    task_uuid = _uuid(task_id)
    root, rows = await _lock_task_tree(session, task_uuid)
    task = rows[task_uuid]
    from swarmdeck.services.tasks import _check_revision

    _check_revision(task, expected_revision)
    hold_uuid = _uuid(hold_id)
    hold = await session.scalar(
        select(TaskHold)
        .where(TaskHold.task_id == task.id, TaskHold.hold_id == hold_uuid)
    )
    if hold is None:
        raise SwarmError(ErrorCode.not_found)
    if hold.kind != HoldKind.system.value:
        raise SwarmError(ErrorCode.forbidden)
    try:
        requested_epoch = rev_to_int(stop_epoch)
    except (TypeError, ValueError) as exc:
        raise _invalid() from exc
    if hold.stop_epoch != requested_epoch:
        raise SwarmError(ErrorCode.state_conflict)
    await session.delete(hold)
    await session.flush()
    now = await _db_now(session)
    old_state = task.state
    changed_state = await _resume_after_hold_change(session, control, task, now=now)
    task.revision += 1
    task.updated_at = now
    await _emit_task(
        session,
        "task.hold_removed",
        task,
        payload={"hold_id": str(hold_uuid), "kind": HoldKind.system.value},
    )
    if changed_state:
        await _emit_task(
            session,
            "task.state_changed",
            task,
            payload={"from": old_state, "to": task.state, "reason": "system_hold_removed"},
        )
    await session.flush()
    return await _snapshot(session, task)
