"""C02: транзакционные команды жизненного цикла задач."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, NamedTuple

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import delete, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import assert_no_secrets
from dontdo.guards.spawn import validate_owner_task_role, validate_spawn
from swarmdeck.core.models.core import (
    AgentRun,
    SystemControl,
    Task,
    TaskHold,
    TaskWait,
    TaskWaitChild,
)
from swarmdeck.services import (
    agent_names,
    decision_history,
    events,
    harness_context,
    resources,
    roles,
    task_metrics,
)
from swarmdeck.services.common import database_errors
from swarmdeck.services.common import db_now as _db_now
from swarmdeck.services.common import invalid as _invalid
from swarmdeck.services.common import uuid_of as _uuid
from swarmdeck.wire.c02_task import (
    Hold,
    OwnerChoice,
    SpawnResult,
    TaskPauseResult,
    TaskResult,
    TaskSnapshot,
    Wait,
)
from swarmdeck.wire.enums import (
    TERMINAL_TASK_STATES,
    CompletionPolicy,
    HoldKind,
    ResultOutcome,
    Role,
    RunStatus,
    TaskSource,
    TaskState,
    WaitReason,
    Watchdog,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard, error_from_validation
from swarmdeck.wire.types import (
    ID,
    Revision,
    decode_cursor,
    encode_cursor,
    format_time,
    int_to_rev,
    rev_to_int,
    text_max,
)

_ID_ADAPTER = TypeAdapter(ID)
OWNER_PRIORITY = 5  # ручные задачи владельца идут первыми (04.1 §5)
MAX_SPAWN_DEPTH = 3  # корень — глубина 0
MAX_CHILDREN_PER_TASK = 5  # idealswarm: до 5 прямых детей
MAX_TASKS_PER_TREE = 50  # решение владельца 2026-10-15: лимит 50 агентов на дерево
RECRUITER_MAX_CHILDREN = 6  # решение владельца Ж49: рекрутер раздаёт не больше 6 исполнителей, глубина дерева до 2
RECRUITER_MAX_DEPTH = 2
CHILD_PRIORITY_CAP = 3  # родитель с приоритетом ≥ 4 не передаёт ребёнку больше 3
_REVISION_ADAPTER = TypeAdapter(Revision)
_TEXT_ADAPTER = TypeAdapter(text_max(4096))
_GOAL_ADAPTER = TypeAdapter(text_max(32 * 1024))  # Wire: goal до 32 KiB
_SUMMARY_ADAPTER = TypeAdapter(text_max(16 * 1024))  # Wire: summary до 16 KiB


PREEMPT_REASON_PREFIX = "owner_preempt:"


def _uuid_list(values: Iterable[uuid.UUID | str]) -> list[uuid.UUID]:
    try:
        result = [_uuid(value) for value in values]
    except TypeError as exc:
        raise _invalid() from exc
    if len(result) != len(set(result)):
        raise _invalid()
    return sorted(result)


def _text(value: str, adapter: TypeAdapter[str] = _TEXT_ADAPTER) -> str:
    try:
        result = adapter.validate_python(value)
    except ValidationError as exc:
        raise error_from_validation(exc) from exc
    try:
        assert_no_secrets(result)
    except GuardViolation as exc:
        raise error_from_guard(exc) from exc
    return result


def _safe_object(value: Mapping[str, Any] | None) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise _invalid()
    result = dict(value)
    try:
        assert_no_secrets(result)
    except GuardViolation as exc:
        raise error_from_guard(exc) from exc
    return result


def _validate_model[T](model: type[T], value: Any) -> T:
    try:
        return model.model_validate(value)
    except ValidationError as exc:
        raise error_from_validation(exc) from exc


def _check_revision(task: Task, expected_revision: str) -> None:
    try:
        expected = rev_to_int(_REVISION_ADAPTER.validate_python(expected_revision))
    except (ValidationError, ValueError, TypeError) as exc:
        raise _invalid() from exc
    if task.revision != expected:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(task.revision))


def _check_system_revision(control: SystemControl, expected_revision: str) -> None:
    try:
        expected = rev_to_int(_REVISION_ADAPTER.validate_python(expected_revision))
    except (ValidationError, ValueError, TypeError) as exc:
        raise _invalid() from exc
    if control.revision != expected:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(control.revision))


log = logging.getLogger(__name__)


async def _note_harness(session: AsyncSession, task: Task, kind: str, summary: str) -> None:
    """Событие управления (cancel/pause/resume) в общий журнал harness-задачи. Сбой журнала не отменяет само управление."""
    if not harness_context.is_harness(task.params):
        return
    from swarmdeck.services import (
        harness_events,  # поздний импорт: harness_events сам зависит от tasks
    )

    try:
        async with session.begin_nested():
            await harness_events.note_control(session, task, kind, summary)
    except Exception:  # noqa: BLE001
        log.warning("событие управления %s не записано", kind)


async def _lock_control(session: AsyncSession, *, update: bool = False) -> SystemControl:
    stmt = (
        select(SystemControl)
        .where(SystemControl.id == 1)
        .execution_options(populate_existing=True)
    )
    stmt = stmt.with_for_update() if update else stmt.with_for_update(read=True)
    control = await session.scalar(stmt)
    if control is None:
        raise SwarmError(ErrorCode.authority_unavailable)
    return control


async def _lock_root(session: AsyncSession, root_id: uuid.UUID) -> Task:
    root = await session.scalar(
        select(Task)
        .where(Task.id == root_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if root is None:
        raise SwarmError(ErrorCode.authority_unavailable)
    return root


async def _lock_task_rows(
    session: AsyncSession, root: Task, task_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, Task]:
    ids = set(task_ids)
    rows: dict[uuid.UUID, Task] = {root.id: root}
    ids.discard(root.id)
    if ids:
        stmt = (
            select(Task)
            .where(Task.id.in_(ids))
            .order_by(Task.id)
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        locked = (await session.scalars(stmt)).all()
        rows.update((task.id, task) for task in locked)
    missing = ids - rows.keys()
    if missing:
        raise SwarmError(ErrorCode.not_found)
    if any(rows[task_id].root_id != root.id for task_id in task_ids):
        raise SwarmError(ErrorCode.forbidden)
    return rows


async def _lock_task_tree(
    session: AsyncSession,
    task_id: uuid.UUID,
    extra_task_ids: Collection[uuid.UUID] = (),
) -> tuple[Task, dict[uuid.UUID, Task]]:
    seed = await session.scalar(select(Task).where(Task.id == task_id))
    if seed is None:
        raise SwarmError(ErrorCode.not_found)
    root = await _lock_root(session, seed.root_id)
    extras = set(extra_task_ids) - {task_id, root.id}
    if extras:
        candidates = (
            await session.execute(select(Task.id, Task.root_id).where(Task.id.in_(extras)))
        ).all()
        if {row.id for row in candidates} != extras:
            raise SwarmError(ErrorCode.not_found)
        if any(row.root_id != root.id for row in candidates):
            raise SwarmError(ErrorCode.forbidden)
    rows = await _lock_task_rows(session, root, {task_id, *extra_task_ids})
    return root, rows


async def _waiter_task_ids(
    session: AsyncSession, child_ids: Collection[uuid.UUID]
) -> set[uuid.UUID]:
    if not child_ids:
        return set()
    stmt = (
        select(TaskWait.task_id)
        .join(Task, Task.id == TaskWait.task_id)
        .join(TaskWaitChild, TaskWaitChild.wait_id == TaskWait.wait_id)
        .where(
            Task.wait_id == TaskWait.wait_id,
            TaskWait.reason == WaitReason.children.value,
            TaskWait.satisfied.is_(False),
            TaskWaitChild.child_task_id.in_(child_ids),
        )
        .distinct()
    )
    return set((await session.scalars(stmt)).all())


async def _subtree_ids(session: AsyncSession, task_id: uuid.UUID) -> set[uuid.UUID]:
    descendants = select(Task.id, Task.parent_id).where(Task.id == task_id).cte(
        name="task_subtree", recursive=True
    )
    descendants = descendants.union(
        select(Task.id, Task.parent_id).join(descendants, Task.parent_id == descendants.c.id)
    )
    return set((await session.scalars(select(descendants.c.id))).all())


async def _hold_rows(session: AsyncSession, task_id: uuid.UUID) -> list[TaskHold]:
    stmt = select(TaskHold).where(TaskHold.task_id == task_id).order_by(TaskHold.hold_id)
    return list((await session.scalars(stmt)).all())


async def _wait_row(
    session: AsyncSession, task: Task, *, for_update: bool = False
) -> TaskWait | None:
    if task.wait_id is None:
        return None
    stmt = select(TaskWait).where(TaskWait.wait_id == task.wait_id)
    if for_update:
        stmt = stmt.with_for_update()
    return await session.scalar(stmt)


async def _wait_children(session: AsyncSession, wait_id: uuid.UUID) -> list[uuid.UUID]:
    stmt = (
        select(TaskWaitChild.child_task_id)
        .where(TaskWaitChild.wait_id == wait_id)
        .order_by(TaskWaitChild.child_task_id)
    )
    return list((await session.scalars(stmt)).all())


def _hold_dto(row: TaskHold) -> Hold:
    return Hold(
        hold_id=str(row.hold_id),
        kind=row.kind,
        reason=row.reason,
        created_at=format_time(row.created_at),
        stop_epoch=None if row.stop_epoch is None else int_to_rev(row.stop_epoch),
    )


async def _snapshot(session: AsyncSession, task: Task) -> TaskSnapshot:
    holds = [_hold_dto(row) for row in await _hold_rows(session, task.id)]
    wait_row = await _wait_row(session, task)
    wait: Wait | None = None
    if wait_row is not None:
        child_ids = await _wait_children(session, wait_row.wait_id)
        wait = Wait(
            wait_id=str(wait_row.wait_id),
            generation=int_to_rev(wait_row.generation),
            reason=wait_row.reason,
            question_id=None if wait_row.question_id is None else str(wait_row.question_id),
            child_task_ids=[str(child_id) for child_id in child_ids],
            completion_policy=wait_row.completion_policy,
            operation_id=None if wait_row.operation_id is None else str(wait_row.operation_id),
            checkpoint_artifact_id=(
                None
                if wait_row.checkpoint_artifact_id is None
                else str(wait_row.checkpoint_artifact_id)
            ),
            satisfied=wait_row.satisfied,
        )
    named = await agent_names.get_for_task(session, task.id)
    try:
        return TaskSnapshot(
            task_id=str(task.id),
            revision=int_to_rev(task.revision),
            parent_task_id=None if task.parent_id is None else str(task.parent_id),
            root_task_id=str(task.root_id),
            retry_of=None if task.retry_of is None else str(task.retry_of),
            role=task.role,
            agent_name=None if named is None else named.name,
            state=task.state,
            wait=wait,
            holds=holds,
            watchdog=task.watchdog,
            active_run_id=None if task.active_run_id is None else str(task.active_run_id),
            run_epoch=int_to_rev(task.run_epoch),
            result_outcome=task.result_outcome,
            artifact_ids=[str(value) for value in task.artifact_ids],
            updated_at=format_time(task.updated_at),
        )
    except ValidationError as exc:
        raise SwarmError(ErrorCode.authority_unavailable) from exc


async def _emit_task(
    session: AsyncSession,
    event_type: str,
    task: Task,
    *,
    payload: dict[str, Any] | None = None,
    correlation_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    consumers: tuple[str, ...] = ("telegram", "jsonl"),
) -> None:
    await events.emit(
        session,
        events.DomainEvent(
            event_type=event_type,
            entity_type="task",
            entity_id=task.id,
            entity_revision=task.revision,
            correlation_id=correlation_id or uuid.uuid4(),
            payload=payload or {},
            task_id=task.id,
            run_id=run_id or task.active_run_id,
            consumers=consumers,
        ),
    )


async def _revoke_task_runs(
    session: AsyncSession, tasks: Sequence[Task], *, now: datetime
) -> None:
    run_ids = {task.active_run_id for task in tasks if task.active_run_id is not None}
    runs: dict[uuid.UUID, AgentRun] = {}
    if run_ids:
        stmt = (
            select(AgentRun)
            .where(AgentRun.run_id.in_(run_ids))
            .order_by(AgentRun.run_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        runs = {run.run_id: run for run in (await session.scalars(stmt)).all()}
    for task in tasks:
        run_id = task.active_run_id
        if run_id is None:
            continue
        run = runs.get(run_id)
        if run is not None:
            if run.lease_state == "active":
                run.lease_state = "revoked"
            if run.status in {RunStatus.starting.value, RunStatus.running.value}:
                run.status = RunStatus.stopping.value
                run.revision += 1
            await resources.begin_release_for_run(session, run.run_id)
        task.active_run_id = None


async def _pause_locked(
    session: AsyncSession,
    control: SystemControl,
    task: Task,
    *,
    hold_id: uuid.UUID,
    kind: HoldKind,
    reason: str,
    stop_epoch: int | None,
    now: datetime,
) -> TaskHold:
    if task.state in TERMINAL_TASK_STATES:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(task.revision))
    if task.state != TaskState.paused.value:
        if task.state in {TaskState.starting.value, TaskState.running.value}:
            await _revoke_task_runs(session, [task], now=now)
        task.resume_state = (
            TaskState.waiting.value if task.state == TaskState.waiting.value else TaskState.queued.value
        )
        task.state = TaskState.paused.value
    hold = TaskHold(
        hold_id=hold_id,
        task_id=task.id,
        kind=kind.value,
        reason=reason,
        stop_epoch=stop_epoch,
        created_at=now,
    )
    session.add(hold)
    task.revision += 1
    task.updated_at = now
    return hold


async def _resume_after_hold_change(
    session: AsyncSession, control: SystemControl, task: Task, *, now: datetime
) -> bool:
    remaining = await session.scalar(
        select(func.count()).select_from(TaskHold).where(TaskHold.task_id == task.id)
    )
    if remaining:
        return False
    if task.state != TaskState.paused.value:
        raise SwarmError(ErrorCode.authority_unavailable)
    wait_row = await _wait_row(session, task)
    destination = (
        TaskState.waiting.value
        if wait_row is not None and not wait_row.satisfied
        else TaskState.queued.value
    )
    task.state = destination
    task.resume_state = None
    if destination == TaskState.queued.value:
        task.queued_at = now
    return True


async def _satisfy_waiters(
    session: AsyncSession,
    control: SystemControl,
    locked_tasks: Mapping[uuid.UUID, Task],
    child_ids: Collection[uuid.UUID],
    *,
    now: datetime,
    correlation_id: uuid.UUID | None = None,
) -> None:
    waiter_ids = await _waiter_task_ids(session, child_ids)
    if not waiter_ids:
        return
    wait_stmt = (
        select(TaskWait)
        .where(TaskWait.task_id.in_(waiter_ids), TaskWait.satisfied.is_(False))
        .order_by(TaskWait.wait_id)
        .with_for_update()
    )
    waits = (await session.scalars(wait_stmt)).all()
    for wait_row in waits:
        parent = locked_tasks.get(wait_row.task_id)
        if parent is None or parent.wait_id != wait_row.wait_id:
            continue
        if parent.state in TERMINAL_TASK_STATES:
            continue
        child_wait_ids = await _wait_children(session, wait_row.wait_id)
        if not child_wait_ids:
            continue
        states = await session.scalars(select(Task.state).where(Task.id.in_(child_wait_ids)))
        if any(state not in {s.value for s in TERMINAL_TASK_STATES} for state in states):
            continue
        wait_row.satisfied = True
        wait_row.satisfied_at = now
        parent.revision += 1
        parent.updated_at = now
        await _emit_task(
            session,
            "task.wait_satisfied",
            parent,
            payload={"wait_id": str(wait_row.wait_id)},
            correlation_id=correlation_id,
        )
        if parent.state == TaskState.waiting.value:
            remaining_holds = await session.scalar(
                select(func.count()).select_from(TaskHold).where(TaskHold.task_id == parent.id)
            )
            if remaining_holds:
                raise SwarmError(ErrorCode.authority_unavailable)
            parent.state = TaskState.queued.value
            parent.resume_state = None
            parent.queued_at = now
            parent.revision += 1
            parent.updated_at = now
            await _emit_task(
                session,
                "task.state_changed",
                parent,
                payload={
                    "from": TaskState.waiting.value,
                    "to": TaskState.queued.value,
                    "reason": "wait_satisfied",
                },
                correlation_id=correlation_id,
            )


@database_errors
async def create_task(
    session: AsyncSession,
    *,
    goal: str,
    created_by: uuid.UUID | str,
    role: Role | str = Role.researcher,
    important: bool = False,
    input_artifact_ids: Iterable[uuid.UUID | str] = (),
    template_id: uuid.UUID | str | None = None,
    template_revision: int | None = None,
    params: Mapping[str, Any] | None = None,
    correlation_id: uuid.UUID | str | None = None,
    system: bool = False,
    execution: str = "default",
    server_id: uuid.UUID | str | None = None,
    chat_session_id: uuid.UUID | str | None = None,
    workspace_revision: str | None = None,
) -> TaskSnapshot:
    """Create an owner task; `auto` is resolved to the base researcher role.

    `system=True` — только для сервера (ревью отчётов): допускает системную роль и помечает источник как `schedule`."""
    control = await _lock_control(session)
    if control.paused:
        raise SwarmError(ErrorCode.system_paused)
    goal = _text(goal, _GOAL_ADAPTER)
    if not goal.strip():
        raise _invalid()
    role_value = role.value if isinstance(role, Role) else role
    if role_value == "auto":
        role_value = Role.researcher.value
    try:
        resolved_role = Role(role_value)
    except (ValueError, TypeError) as exc:
        raise _invalid() from exc
    try:
        if not system:
            validate_owner_task_role(resolved_role.value)
    except GuardViolation as exc:
        raise error_from_guard(exc) from exc
    if type(important) is not bool:
        raise _invalid()
    task_params = _safe_object(params)
    if harness_context.is_harness(task_params):
        raise _invalid()
    context = await harness_context.validate(
        session, owner_id=_uuid(created_by), execution=execution, server_id=server_id,
        chat_session_id=chat_session_id, workspace_revision=workspace_revision,
    )
    if context is not None:
        task_params["harness_v1"] = context
    artifacts = _uuid_list(input_artifact_ids)
    if (template_id is None) != (template_revision is None):
        raise _invalid()
    parsed_template = None if template_id is None else _uuid(template_id)
    if template_revision is not None and (type(template_revision) is not int or template_revision < 0):
        raise _invalid()
    created_by_id = _uuid(created_by)
    corr = None if correlation_id is None else _uuid(correlation_id)
    task_id = uuid.uuid4()
    now = await _db_now(session)
    task = Task(
        id=task_id,
        parent_id=None,
        root_id=task_id,
        retry_of=None,
        depth=0,
        role=resolved_role.value,
        priority=OWNER_PRIORITY if not system else CHILD_PRIORITY_CAP,
        source=TaskSource.owner.value if not system else TaskSource.schedule.value,
        goal=goal,
        params=task_params,
        important=important,
        template_id=parsed_template,
        template_revision=template_revision,
        input_artifact_ids=artifacts,
        child_request_id=None,
        created_by=created_by_id,
        state=TaskState.queued.value,
        revision=1,
        resume_state=None,
        watchdog=Watchdog.ok.value,
        active_run_id=None,
        run_epoch=0,
        wait_id=None,
        wait_generation=0,
        result_outcome=None,
        result=None,
        artifact_ids=[],
        queued_at=now,
        created_at=now,
        updated_at=now,
    )
    session.add(task)
    await session.flush()
    await agent_names.assign(session, task.id, task.role)
    await _emit_task(
        session,
        "task.created",
        task,
        payload={"role": task.role, "state": task.state, "source": task.source},
        correlation_id=corr,
    )
    return await _snapshot(session, task)


@database_errors
async def get_task_snapshot(session: AsyncSession, task_id: uuid.UUID | str, *, owner_id=None) -> TaskSnapshot:
    if owner_id is not None:
        await require_owner(session, task_id, owner_id)
    task_uuid = _uuid(task_id)
    task = await session.scalar(select(Task).where(Task.id == task_uuid))
    if task is None:
        raise SwarmError(ErrorCode.not_found)
    return await _snapshot(session, task)


TASK_PAGE_MAX = 200


async def require_owner(session, task_id, owner_id):
    from sqlalchemy.orm import aliased
    root = aliased(Task)
    task = await session.scalar(select(Task).join(root, root.id == Task.root_id).where(
        Task.id == _uuid(task_id), root.created_by == _uuid(owner_id),
    ).execution_options(populate_existing=True))
    if task is None:
        raise SwarmError(ErrorCode.not_found)
    return task


async def require_live_access(session, task_id, owner_id):
    """Чужая живая сессия — 403 при включённой матрице ролей, иначе 404."""
    try:
        return await require_owner(session, task_id, owner_id)
    except SwarmError as exc:
        if exc.code != ErrorCode.not_found or not roles.enabled():
            raise
        exists = await session.scalar(select(Task.id).where(Task.id == _uuid(task_id)))
        if exists is not None:
            roles.require(roles.Role.other, roles.Action.view_live)
        raise


class TaskPage(NamedTuple):
    items: list[TaskSnapshot]
    next_cursor: str | None


def _encode_task_cursor(task: Task) -> str:
    raw = json.dumps([task.updated_at.isoformat(), str(task.id)]).encode()
    return encode_cursor(raw)


def _decode_task_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        stamp, task_id = json.loads(decode_cursor(cursor))
        return datetime.fromisoformat(stamp), uuid.UUID(task_id)
    except (ValueError, TypeError, SwarmError) as exc:
        raise _invalid() from exc


@database_errors
async def list_task_snapshots(
    session: AsyncSession,
    *,
    state: TaskState | None = None,
    root_task_id: uuid.UUID | str | None = None,
    parent_task_id: uuid.UUID | str | None = None,
    cursor: str | None = None,
    limit: int = 100,
    owner_id: uuid.UUID | None = None,
) -> TaskPage:
    """Страница задач, новые первыми; keyset по (updated_at, id), курсор непрозрачный."""
    if not 1 <= limit <= TASK_PAGE_MAX:
        raise _invalid()
    query = select(Task).order_by(Task.updated_at.desc(), Task.id.desc()).limit(limit + 1)
    if owner_id is not None:
        from sqlalchemy.orm import aliased
        root = aliased(Task)
        query = query.join(root, root.id == Task.root_id).where(root.created_by == owner_id)
    if state is not None:
        query = query.where(Task.state == state.value)
    if root_task_id is not None:
        query = query.where(Task.root_id == _uuid(root_task_id))
    if parent_task_id is not None:
        query = query.where(Task.parent_id == _uuid(parent_task_id))
    if cursor is not None:
        stamp, last_id = _decode_task_cursor(cursor)
        query = query.where(tuple_(Task.updated_at, Task.id) < tuple_(stamp, last_id))
    rows = list((await session.scalars(query)).all())
    more = len(rows) > limit
    rows = rows[:limit]
    items = [await _snapshot(session, row) for row in rows]
    return TaskPage(items, _encode_task_cursor(rows[-1]) if more else None)


@database_errors
async def get_task_result(session: AsyncSession, task_id: uuid.UUID | str) -> TaskResult | None:
    task_uuid = _uuid(task_id)
    task = await session.scalar(select(Task).where(Task.id == task_uuid))
    if task is None:
        raise SwarmError(ErrorCode.not_found)
    if task.result is None:
        return None
    try:
        return TaskResult.model_validate(task.result)
    except ValidationError as exc:
        raise SwarmError(ErrorCode.authority_unavailable) from exc


@database_errors
async def pause_task(
    session: AsyncSession,
    task_id: uuid.UUID | str,
    *,
    expected_revision: str,
    reason: str,
    correlation_id: uuid.UUID | str | None = None,
) -> TaskPauseResult:
    control = await _lock_control(session)
    task_uuid = _uuid(task_id)
    root, rows = await _lock_task_tree(session, task_uuid)
    task = rows[task_uuid]
    _check_revision(task, expected_revision)
    hold_reason = _text(reason)
    corr = None if correlation_id is None else _uuid(correlation_id)
    now = await _db_now(session)
    hold_id = uuid.uuid4()
    hold_row = await _pause_locked(
        session,
        control,
        task,
        hold_id=hold_id,
        kind=HoldKind.owner,
        reason=hold_reason,
        stop_epoch=None,
        now=now,
    )
    await _emit_task(
        session,
        "task.hold_added",
        task,
        payload={"hold_id": str(hold_id), "kind": HoldKind.owner.value},
        correlation_id=corr,
    )
    await _note_harness(session, task, "task_paused", "задача поставлена на паузу владельцем; физическая остановка отдельно")
    await session.flush()
    return TaskPauseResult(hold=_hold_dto(hold_row), task=await _snapshot(session, task))


@database_errors
async def preempt_task(
    session: AsyncSession,
    task_id: uuid.UUID | str,
    *,
    expected_revision: str,
    for_task_id: uuid.UUID | str,
    correlation_id: uuid.UUID | str | None = None,
) -> TaskPauseResult:
    """Вытеснение («Запустить сейчас», ORCH-04): `running` задача ставится на паузу с hold `preempt`; её run отзывается, ресурс
    уходит в освобождение. Причина хранит id задачи, ради которой освобождено место. Чекпоинт проверяет вызывающий."""
    control = await _lock_control(session)
    task_uuid, for_uuid = _uuid(task_id), _uuid(for_task_id)
    root, rows = await _lock_task_tree(session, task_uuid)
    task = rows[task_uuid]
    _check_revision(task, expected_revision)
    if task.state != TaskState.running.value:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(task.revision))
    now = await _db_now(session)
    hold_id = uuid.uuid4()
    hold_row = await _pause_locked(
        session,
        control,
        task,
        hold_id=hold_id,
        kind=HoldKind.preempt,
        reason=f"{PREEMPT_REASON_PREFIX}{for_uuid}",
        stop_epoch=None,
        now=now,
    )
    await _emit_task(
        session,
        "task.hold_added",
        task,
        payload={"hold_id": str(hold_id), "kind": HoldKind.preempt.value},
        correlation_id=None if correlation_id is None else _uuid(correlation_id),
    )
    await session.flush()
    return TaskPauseResult(hold=_hold_dto(hold_row), task=await _snapshot(session, task))


@database_errors
async def resume_task(
    session: AsyncSession,
    task_id: uuid.UUID | str,
    *,
    expected_revision: str,
    hold_id: uuid.UUID | str,
    correlation_id: uuid.UUID | str | None = None,
) -> TaskSnapshot:
    control = await _lock_control(session)
    task_uuid = _uuid(task_id)
    root, rows = await _lock_task_tree(session, task_uuid)
    task = rows[task_uuid]
    _check_revision(task, expected_revision)
    hold_uuid = _uuid(hold_id)
    hold = await session.scalar(
        select(TaskHold)
        .where(TaskHold.task_id == task.id, TaskHold.hold_id == hold_uuid)
    )
    if hold is None:
        raise SwarmError(ErrorCode.not_found)
    if hold.kind not in {HoldKind.owner.value, HoldKind.preempt.value}:
        raise SwarmError(ErrorCode.forbidden)
    if task.state in TERMINAL_TASK_STATES:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(task.revision))
    await session.delete(hold)
    await session.flush()
    now = await _db_now(session)
    changed_state = await _resume_after_hold_change(session, control, task, now=now)
    task.revision += 1
    task.updated_at = now
    corr = None if correlation_id is None else _uuid(correlation_id)
    await _emit_task(
        session,
        "task.hold_removed",
        task,
        payload={"hold_id": str(hold_uuid), "kind": hold.kind},
        correlation_id=corr,
    )
    if changed_state:
        await _emit_task(
            session,
            "task.state_changed",
            task,
            payload={"from": TaskState.paused.value, "to": task.state, "reason": "hold_removed"},
            correlation_id=corr,
        )
    if changed_state:
        await _note_harness(session, task, "task_resumed", "пауза снята владельцем")
    await session.flush()
    return await _snapshot(session, task)


@database_errors
async def cancel_task(
    session: AsyncSession,
    task_id: uuid.UUID | str,
    *,
    expected_revision: str,
    subtree: bool = False,
    reason: str = "Отменено владельцем.",
    correlation_id: uuid.UUID | str | None = None,
) -> TaskSnapshot:
    control = await _lock_control(session)
    task_uuid = _uuid(task_id)
    seed = await session.scalar(select(Task).where(Task.id == task_uuid))
    if seed is None:
        raise SwarmError(ErrorCode.not_found)
    root = await _lock_root(session, seed.root_id)
    ids = await _subtree_ids(session, task_uuid) if subtree else {task_uuid}
    waiter_ids = await _waiter_task_ids(session, ids)
    rows = await _lock_task_rows(session, root, ids | waiter_ids)
    task = rows[task_uuid]
    _check_revision(task, expected_revision)
    if task.state in TERMINAL_TASK_STATES:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(task.revision))
    cancel_reason = _text(reason)
    corr = None if correlation_id is None else _uuid(correlation_id)
    now = await _db_now(session)
    ordered = sorted((rows[value] for value in ids), key=lambda row: row.id)
    changed = [row for row in ordered if row.state not in TERMINAL_TASK_STATES]
    await _revoke_task_runs(session, changed, now=now)
    for current in changed:
        old_state = current.state
        result = TaskResult(
            summary="Задача отменена.",
            reason=cancel_reason,
            limitations=[],
            artifact_ids=[str(value) for value in current.artifact_ids],
            test_result_ids=[],
        )
        current.state = TaskState.cancelled.value
        current.resume_state = None
        current.result_outcome = ResultOutcome.cancelled.value
        current.result = result.model_dump(mode="json")
        current.active_run_id = None
        current.revision += 1
        current.updated_at = now
        await session.execute(delete(TaskHold).where(TaskHold.task_id == current.id))
        await _emit_task(
            session,
            "task.state_changed",
            current,
            payload={"from": old_state, "to": TaskState.cancelled.value, "reason": "cancelled"},
            correlation_id=corr,
        )
        await _note_harness(session, current, "task_cancelled", "задача отменена владельцем (логически); физическая остановка отдельно")
        await decision_history.record(
            session, subject_kind="task", subject_id=current.id, action="cancelled", actor_id=None,
            project_id=decision_history.project_of(current.params), payload={"role": current.role, "from": old_state},
        )
        await task_metrics.record_task_metrics(session, current, now=now)
    await session.flush()
    await _satisfy_waiters(
        session, control, rows, {row.id for row in changed}, now=now, correlation_id=corr
    )
    await session.flush()
    return await _snapshot(session, task)


@database_errors
async def retry_task(
    session: AsyncSession,
    task_id: uuid.UUID | str,
    *,
    expected_revision: str,
    correlation_id: uuid.UUID | str | None = None,
) -> TaskSnapshot:
    control = await _lock_control(session)
    if control.paused:
        raise SwarmError(ErrorCode.system_paused)
    task_uuid = _uuid(task_id)
    root, rows = await _lock_task_tree(session, task_uuid)
    old = rows[task_uuid]
    if harness_context.is_harness(old.params):
        raise SwarmError(ErrorCode.unsupported_feature)
    _check_revision(old, expected_revision)
    if old.state not in TERMINAL_TASK_STATES:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(old.revision))
    try:
        validate_owner_task_role(old.role)
    except GuardViolation as exc:
        raise error_from_guard(exc) from exc
    corr = None if correlation_id is None else _uuid(correlation_id)
    now = await _db_now(session)
    task_id_new = uuid.uuid4()
    task = Task(
        id=task_id_new,
        parent_id=None,
        root_id=task_id_new,
        retry_of=old.id,
        depth=0,
        role=old.role,
        source=TaskSource.retry.value,
        goal=old.goal,
        params=dict(old.params or {}),
        important=old.important,
        priority=old.priority,
        template_id=old.template_id,
        template_revision=old.template_revision,
        input_artifact_ids=list(old.input_artifact_ids or []),
        child_request_id=None,
        created_by=old.created_by,
        state=TaskState.queued.value,
        revision=1,
        resume_state=None,
        watchdog=Watchdog.ok.value,
        active_run_id=None,
        run_epoch=0,
        wait_id=None,
        wait_generation=0,
        result_outcome=None,
        result=None,
        artifact_ids=[],
        queued_at=now,
        created_at=now,
        updated_at=now,
    )
    session.add(task)
    await session.flush()
    await agent_names.assign(session, task.id, task.role)
    await _emit_task(
        session,
        "task.created",
        task,
        payload={"role": task.role, "state": task.state, "source": task.source},
        correlation_id=corr,
    )
    await _emit_task(
        session,
        "task.retry_created",
        old,
        payload={"retry_task_id": str(task.id)},
        correlation_id=corr,
        # Original attempt is unchanged: retain feed/JSONL history, not a new result notification.
        # The new attempt has its own task.created and will announce its own terminal result.
        consumers=("jsonl",),
    )
    return await _snapshot(session, task)


def _harness_child_context(params: Any) -> dict[str, str] | None:
    """Контекст harness родителя для ребёнка; None — контекст не исполним (spawn остаётся недоступным)."""
    context = params.get("harness_v1") if isinstance(params, Mapping) else None
    keys = ("server_id", "chat_session_id", "workspace_revision")
    if (not isinstance(context, Mapping) or context.get("execution") != "harness"
            or not all(isinstance(context.get(key), str) and context[key] for key in keys)):
        return None
    return {"execution": "harness", **{key: context[key] for key in keys}}


@database_errors
async def spawn_child(
    session: AsyncSession,
    parent_task_id: uuid.UUID | str,
    *,
    run_id: uuid.UUID | str,
    run_token: str,
    expected_revision: str,
    child_request_id: uuid.UUID | str,
    role: Role | str,
    goal: str,
    input_artifact_ids: Iterable[uuid.UUID | str] = (),
    capabilities: Iterable[str] = (),
    correlation_id: uuid.UUID | str | None = None,
) -> SpawnResult:
    control = await _lock_control(session)
    if control.paused:
        raise SwarmError(ErrorCode.system_paused)
    parent_uuid = _uuid(parent_task_id)
    root, rows = await _lock_task_tree(session, parent_uuid)
    parent = rows[parent_uuid]
    harness_parent = harness_context.is_harness(parent.params)
    if harness_parent and _harness_child_context(parent.params) is None:
        raise SwarmError(ErrorCode.unsupported_feature)
    from swarmdeck.services.leases import _authorize_run_locked

    run = await _authorize_run_locked(
        session, control, parent, _uuid(run_id), run_token, allow_starting=False
    )
    if "children.spawn" not in run.capabilities:  # цикл агента не предлагает spawn без права, но HTTP-путь обязан проверять сам
        raise SwarmError(ErrorCode.forbidden)
    role_value = role.value if isinstance(role, Role) else role
    goal = _text(goal, _GOAL_ADAPTER)
    if not goal.strip() or not isinstance(role_value, str):
        raise _invalid()
    artifacts = _uuid_list(input_artifact_ids)
    try:
        raw_capabilities = list(capabilities)
    except TypeError as exc:
        raise _invalid() from exc
    if any(not isinstance(value, str) or not value for value in raw_capabilities):
        raise _invalid()
    # Потолок ребёнка: запрошенные права, а без запроса — права родителя (пустой потолок лишил бы ребёнка всех прав).
    requested_caps = sorted(set(raw_capabilities)) or sorted(run.capabilities)
    try:
        validate_spawn(
            role=role_value,
            parent_capabilities=run.capabilities,
            child_capabilities=requested_caps,
        )
    except GuardViolation as exc:
        raise error_from_guard(exc) from exc
    if harness_parent:
        from swarmdeck.services.delegate_safety import tool_fence

        requested_caps = sorted(tool_fence(role_value, requested_caps))
    request_uuid = _uuid(child_request_id)
    existing = await session.scalar(
        select(Task).where(Task.parent_id == parent.id, Task.child_request_id == request_uuid)
    )
    if existing is not None:
        existing_caps = sorted((existing.params or {}).get("capability_ceiling", []))
        same_request = (
            existing.role == role_value
            and existing.goal == goal
            and list(existing.input_artifact_ids or []) == artifacts
            and (sorted(tool_fence(role_value, existing_caps)) if harness_parent else existing_caps) == requested_caps
        )
        if not same_request:
            raise SwarmError(ErrorCode.idempotency_conflict)
        return SpawnResult(
            child_task=await _snapshot(session, existing),
            parent_revision=int_to_rev(parent.revision),
        )
    _check_revision(parent, expected_revision)
    if parent.state != TaskState.running.value:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(parent.revision))
    # страховка от разрастания дерева: агенты порождали подзадачи рекурсивно (глубина 33 за час)
    max_depth = RECRUITER_MAX_DEPTH if root.role == Role.recruiter.value else MAX_SPAWN_DEPTH
    if parent.depth + 1 > max_depth:
        raise SwarmError(ErrorCode.forbidden, "Лимит вложенности подзадач: делай работу сам, а не порождай новые подзадачи.")
    siblings = await session.scalar(select(func.count()).select_from(Task).where(Task.parent_id == parent.id))
    in_tree = await session.scalar(select(func.count()).select_from(Task).where(Task.root_id == parent.root_id))
    max_children = RECRUITER_MAX_CHILDREN if parent.role == Role.recruiter.value else MAX_CHILDREN_PER_TASK
    if (siblings or 0) >= max_children or (in_tree or 0) >= MAX_TASKS_PER_TREE:
        raise SwarmError(ErrorCode.forbidden, "Лимит подзадач исчерпан: заверши работу с тем, что уже выяснено.")
    corr = None if correlation_id is None else _uuid(correlation_id)
    now = await _db_now(session)
    child_id = uuid.uuid4()
    child_params: dict[str, Any] = {"capability_ceiling": requested_caps}
    if harness_parent:
        child_params["harness_v1"] = _harness_child_context(parent.params)  # тот же сервер, чат и неизменяемая ревизия входа
    child = Task(
        id=child_id,
        parent_id=parent.id,
        root_id=parent.root_id,
        retry_of=None,
        depth=parent.depth + 1,
        role=role_value,
        source=TaskSource.spawn.value,
        goal=goal,
        params=child_params,
        important=False,
        priority=min(parent.priority, CHILD_PRIORITY_CAP),  # снимок родителя без повышения (04.1 §5)
        template_id=None,
        template_revision=None,
        input_artifact_ids=artifacts,
        child_request_id=request_uuid,
        created_by=parent.created_by,
        state=TaskState.queued.value,
        revision=1,
        resume_state=None,
        watchdog=Watchdog.ok.value,
        active_run_id=None,
        run_epoch=0,
        wait_id=None,
        wait_generation=0,
        result_outcome=None,
        result=None,
        artifact_ids=[],
        queued_at=now,
        created_at=now,
        updated_at=now,
    )
    session.add(child)
    await session.flush()
    await agent_names.assign(session, child.id, child.role)
    parent.revision += 1
    parent.updated_at = now
    await session.flush()
    await _emit_task(
        session,
        "task.created",
        child,
        payload={"role": child.role, "state": child.state, "source": child.source},
        correlation_id=corr,
    )
    await _emit_task(
        session,
        "task.spawned",
        parent,
        payload={"child_task_id": str(child.id), "child_request_id": str(request_uuid)},
        correlation_id=corr,
        run_id=run.run_id,
    )
    return SpawnResult(
        child_task=await _snapshot(session, child),
        parent_revision=int_to_rev(parent.revision),
    )


@database_errors
async def wait_for_children(
    session: AsyncSession,
    task_id: uuid.UUID | str,
    *,
    run_id: uuid.UUID | str,
    run_token: str,
    expected_revision: str,
    child_task_ids: Iterable[uuid.UUID | str],
    completion_policy: CompletionPolicy | str = CompletionPolicy.all_terminal,
    checkpoint_artifact_id: uuid.UUID | str,
    step_seq: int | None = None,
    correlation_id: uuid.UUID | str | None = None,
) -> TaskSnapshot:
    control = await _lock_control(session)
    if control.paused:
        raise SwarmError(ErrorCode.system_paused)
    task_uuid = _uuid(task_id)
    children = _uuid_list(child_task_ids)
    if not children:
        raise _invalid()
    try:
        policy = CompletionPolicy(completion_policy)
    except (ValueError, TypeError) as exc:
        raise _invalid() from exc
    if policy != CompletionPolicy.all_terminal:
        raise _invalid()
    checkpoint_id = _uuid(checkpoint_artifact_id)
    root, rows = await _lock_task_tree(session, task_uuid, children)
    task = rows[task_uuid]
    from swarmdeck.services.leases import _authorize_run_locked, _insert_checkpoint_locked

    run = await _authorize_run_locked(
        session, control, task, _uuid(run_id), run_token, allow_starting=False
    )
    _check_revision(task, expected_revision)
    if task.state != TaskState.running.value:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(task.revision))
    await _assert_descendants(session, task.id, children)
    now = await _db_now(session)
    wait_id = uuid.uuid4()
    generation = task.wait_generation + 1
    checkpoint = await _insert_checkpoint_locked(
        session,
        task,
        run,
        step_seq=step_seq,
        summary_artifact_id=checkpoint_id,
        child_task_ids=children,
        wait_id=wait_id,
    )
    del checkpoint
    child_states = {
        child.id: child.state for child in (rows[child_id] for child_id in children)
    }
    all_terminal = all(state in {value.value for value in TERMINAL_TASK_STATES} for state in child_states.values())
    wait_row = TaskWait(
        wait_id=wait_id,
        task_id=task.id,
        generation=generation,
        reason=WaitReason.children.value,
        question_id=None,
        question=None,
        choices=[],
        answer=None,
        completion_policy=policy.value,
        operation_id=None,
        checkpoint_artifact_id=checkpoint_id,
        satisfied=all_terminal,
        created_at=now,
        satisfied_at=now if all_terminal else None,
    )
    session.add(wait_row)
    for child_id in children:
        session.add(TaskWaitChild(wait_id=wait_id, child_task_id=child_id))
    old_state = task.state
    task.wait_id = wait_id
    task.wait_generation = generation
    task.state = TaskState.waiting.value
    task.revision += 1
    task.updated_at = now
    await _revoke_task_runs(session, [task], now=now)
    await _emit_task(
        session,
        "task.state_changed",
        task,
        payload={"from": old_state, "to": TaskState.waiting.value, "reason": "children"},
        correlation_id=None if correlation_id is None else _uuid(correlation_id),
        run_id=run.run_id,
    )
    if all_terminal:
        task.state = TaskState.queued.value
        task.revision += 1
        task.queued_at = now
        task.updated_at = now
        await _emit_task(
            session,
            "task.wait_satisfied",
            task,
            payload={"wait_id": str(wait_id)},
            correlation_id=None if correlation_id is None else _uuid(correlation_id),
            run_id=run.run_id,
        )
        await _emit_task(
            session,
            "task.state_changed",
            task,
            payload={"from": TaskState.waiting.value, "to": TaskState.queued.value, "reason": "wait_satisfied"},
            correlation_id=None if correlation_id is None else _uuid(correlation_id),
            run_id=run.run_id,
        )
    await session.flush()
    return await _snapshot(session, task)


async def _assert_descendants(
    session: AsyncSession, parent_id: uuid.UUID, child_ids: Collection[uuid.UUID]
) -> None:
    descendants = select(Task.id).where(Task.parent_id == parent_id).cte(
        name="task_descendants", recursive=True
    )
    descendants = descendants.union(
        select(Task.id).join(descendants, Task.parent_id == descendants.c.id)
    )
    found = set((await session.scalars(select(descendants.c.id))).all())
    if not set(child_ids).issubset(found):
        raise SwarmError(ErrorCode.forbidden)


@database_errors
async def ask_owner(
    session: AsyncSession,
    task_id: uuid.UUID | str,
    *,
    run_id: uuid.UUID | str,
    run_token: str,
    expected_revision: str,
    question: str,
    choices: Sequence[OwnerChoice | Mapping[str, str]] = (),
    checkpoint_artifact_id: uuid.UUID | str,
    step_seq: int | None = None,
    correlation_id: uuid.UUID | str | None = None,
) -> TaskSnapshot:
    control = await _lock_control(session)
    if control.paused:
        raise SwarmError(ErrorCode.system_paused)
    task_uuid = _uuid(task_id)
    root, rows = await _lock_task_tree(session, task_uuid)
    task = rows[task_uuid]
    from swarmdeck.services.leases import _authorize_run_locked, _insert_checkpoint_locked

    run = await _authorize_run_locked(
        session, control, task, _uuid(run_id), run_token, allow_starting=False
    )
    _check_revision(task, expected_revision)
    if task.state != TaskState.running.value:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(task.revision))
    question_text = _text(question)
    if not question_text.strip():
        raise _invalid()
    choice_models = [_validate_model(OwnerChoice, choice) for choice in choices]
    if len(choice_models) > 4 or len({choice.choice_id for choice in choice_models}) != len(choice_models):
        raise _invalid()
    choices_data = [choice.model_dump(mode="json") for choice in choice_models]
    try:
        assert_no_secrets(choices_data)
    except GuardViolation as exc:
        raise error_from_guard(exc) from exc
    artifact_id = _uuid(checkpoint_artifact_id)
    now = await _db_now(session)
    wait_id = uuid.uuid4()
    question_id = uuid.uuid4()
    generation = task.wait_generation + 1
    await _insert_checkpoint_locked(
        session,
        task,
        run,
        step_seq=step_seq,
        summary_artifact_id=artifact_id,
        wait_id=wait_id,
    )
    wait_row = TaskWait(
        wait_id=wait_id,
        task_id=task.id,
        generation=generation,
        reason=WaitReason.owner.value,
        question_id=question_id,
        question=question_text,
        choices=choices_data,
        answer=None,
        completion_policy=None,
        operation_id=None,
        checkpoint_artifact_id=artifact_id,
        satisfied=False,
        created_at=now,
        satisfied_at=None,
    )
    session.add(wait_row)
    old_state = task.state
    task.wait_id = wait_id
    task.wait_generation = generation
    task.state = TaskState.waiting.value
    task.revision += 1
    task.updated_at = now
    await _revoke_task_runs(session, [task], now=now)
    corr = None if correlation_id is None else _uuid(correlation_id)
    await _emit_task(
        session,
        "task.state_changed",
        task,
        payload={"from": old_state, "to": TaskState.waiting.value, "reason": "owner"},
        correlation_id=corr,
        run_id=run.run_id,
    )
    await _emit_task(
        session,
        "task.owner_question_asked",
        task,
        payload={
            "question_id": str(question_id),
            "question": question_text,
            "choices": choices_data,
        },
        correlation_id=corr,
        run_id=run.run_id,
    )
    await session.flush()
    return await _snapshot(session, task)


@database_errors
async def list_owner_questions(
    session: AsyncSession, *, limit: int = 50, owner_id: uuid.UUID | None = None,
) -> list[dict[str, Any]]:
    """Все открытые вопросы агентов владельцу одним списком (экран «Вопросы» в панели): задачи в waiting/paused
    с неудовлетворённым ожиданием reason=owner. Ответ идёт через обычный `answer_owner` по task_id."""
    stmt = (
        select(Task, TaskWait)
        .join(TaskWait, TaskWait.wait_id == Task.wait_id)
        .where(
            Task.state.in_((TaskState.waiting.value, TaskState.paused.value)),
            TaskWait.reason == WaitReason.owner.value,
            TaskWait.satisfied.is_(False),
            TaskWait.question_id.is_not(None),
        )
        .order_by(Task.updated_at.desc())
        .limit(limit)
    )
    if owner_id is not None:
        from sqlalchemy.orm import aliased
        root = aliased(Task)
        stmt = stmt.join(root, root.id == Task.root_id).where(root.created_by == owner_id)
    items: list[dict[str, Any]] = []
    for task, wait in (await session.execute(stmt)).all():
        one_line = " ".join(task.goal.split())
        items.append(
            {
                "task_id": str(task.id),
                "role": task.role,
                "state": task.state,
                "revision": int_to_rev(task.revision),
                "goal_preview": one_line[:200],
                "question_id": str(wait.question_id),
                "question": wait.question or "",
                "choices": [
                    {"choice_id": str(c["choice_id"]), "label": str(c["label"])} for c in (wait.choices or [])
                ],
                "updated_at": format_time(task.updated_at),
            }
        )
    return items


@database_errors
async def get_owner_question(session: AsyncSession, task_id: uuid.UUID | str) -> dict[str, Any] | None:
    """Открытый вопрос агента владельцу (текст и варианты) или `None`, если задача ничего не спрашивает."""
    task = await session.scalar(select(Task).where(Task.id == _uuid(task_id)))
    if task is None:
        raise SwarmError(ErrorCode.not_found)
    wait = await _wait_row(session, task, for_update=False)
    if wait is None or wait.reason != WaitReason.owner.value or wait.satisfied or wait.question_id is None:
        return None
    return {
        "question_id": str(wait.question_id), "question": wait.question or "",
        "choices": [{"choice_id": str(c["choice_id"]), "label": str(c["label"])} for c in (wait.choices or [])],
    }


@database_errors
async def answer_owner(
    session: AsyncSession,
    task_id: uuid.UUID | str,
    *,
    expected_revision: str,
    question_id: uuid.UUID | str,
    choice_id: uuid.UUID | str | None = None,
    text: str | None = None,
    correlation_id: uuid.UUID | str | None = None,
    actor_id: uuid.UUID | str | None = None,
    by: str = "owner",
) -> TaskSnapshot:
    """Ответ на вопрос агента: `actor_id` — кто ответил, `by` — канал ответа.

    `by` нужен отдельно от `actor_id`: автоответчик (`waits_responder`) отвечает без человека, и по
    одному лишь `actor_id=None` в истории решений нельзя отличить его от ответа владельца."""
    await _lock_control(session)
    task_uuid = _uuid(task_id)
    root, rows = await _lock_task_tree(session, task_uuid)
    task = rows[task_uuid]
    _check_revision(task, expected_revision)
    wait_row = await _wait_row(session, task, for_update=True)
    if (
        wait_row is None
        or wait_row.reason != WaitReason.owner.value
        or wait_row.satisfied
        or wait_row.question_id != _uuid(question_id)
    ):
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(task.revision))
    if task.state not in {TaskState.waiting.value, TaskState.paused.value}:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(task.revision))
    choice_uuid = None if choice_id is None else _uuid(choice_id)
    answer_text = None if text is None else _text(text)
    if choice_uuid is None and (answer_text is None or not answer_text.strip()):
        raise _invalid()
    if choice_uuid is not None:
        choice_ids = {
            _uuid(choice["choice_id"]) for choice in (wait_row.choices or []) if "choice_id" in choice
        }
        if choice_uuid not in choice_ids:
            raise SwarmError(ErrorCode.validation_error)
    answer: dict[str, str | None] = {
        "choice_id": None if choice_uuid is None else str(choice_uuid),
        "text": answer_text,
    }
    try:
        assert_no_secrets(answer)
    except GuardViolation as exc:
        raise error_from_guard(exc) from exc
    now = await _db_now(session)
    old_state = task.state
    wait_row.answer = answer
    wait_row.satisfied = True
    wait_row.satisfied_at = now
    task.revision += 1
    task.updated_at = now
    changed_state = False
    if task.state == TaskState.waiting.value:
        remaining_holds = await session.scalar(
            select(func.count()).select_from(TaskHold).where(TaskHold.task_id == task.id)
        )
        if remaining_holds:
            raise SwarmError(ErrorCode.authority_unavailable)
        task.state = TaskState.queued.value
        task.resume_state = None
        task.queued_at = now
        changed_state = True
    corr = None if correlation_id is None else _uuid(correlation_id)
    await _emit_task(
        session,
        "task.wait_satisfied",
        task,
        payload={"wait_id": str(wait_row.wait_id), "question_id": str(wait_row.question_id)},
        correlation_id=corr,
    )
    if changed_state:
        task.revision += 1
        task.updated_at = now
        await _emit_task(
            session,
            "task.state_changed",
            task,
            payload={"from": old_state, "to": task.state, "reason": "owner_answer"},
            correlation_id=corr,
        )
    await decision_history.record(
        session, subject_kind="ask", subject_id=wait_row.question_id, action="answered",
        actor_id=None if actor_id is None else _uuid(actor_id),
        project_id=decision_history.project_of(task.params),
        payload={
            "task_id": str(task.id), "choice_id": answer["choice_id"], "free_text": answer_text is not None,
            "by": by,
        },
    )
    await session.flush()
    return await _snapshot(session, task)


@database_errors
async def finish_task(
    session: AsyncSession,
    task_id: uuid.UUID | str,
    *,
    run_id: uuid.UUID | str,
    run_token: str,
    expected_revision: str,
    outcome: ResultOutcome | str,
    summary: str,
    reason: str | None = None,
    limitations: Iterable[str] = (),
    artifact_ids: Iterable[uuid.UUID | str] = (),
    test_result_ids: Iterable[uuid.UUID | str] = (),
    correlation_id: uuid.UUID | str | None = None,
) -> TaskSnapshot:
    try:
        result_outcome = ResultOutcome(outcome)
    except (ValueError, TypeError) as exc:
        raise _invalid() from exc
    if result_outcome == ResultOutcome.cancelled:
        raise SwarmError(ErrorCode.validation_error)
    summary_text = _text(summary, _SUMMARY_ADAPTER)
    if not summary_text.strip():
        raise _invalid()
    reason_text = None if reason is None else _text(reason)
    if result_outcome == ResultOutcome.failed and (reason_text is None or not reason_text.strip()):
        raise _invalid()
    if result_outcome != ResultOutcome.failed and reason_text is not None:
        raise _invalid()
    result = _validate_model(
        TaskResult,
        {
            "summary": summary_text,
            "reason": reason_text,
            "limitations": [_text(value) for value in limitations],
            "artifact_ids": [str(value) for value in _uuid_list(artifact_ids)],
            "test_result_ids": [str(value) for value in _uuid_list(test_result_ids)],
        },
    )
    try:
        assert_no_secrets(result.model_dump(mode="json"))
    except GuardViolation as exc:
        raise error_from_guard(exc) from exc
    control = await _lock_control(session)
    task_uuid = _uuid(task_id)
    seed = await session.scalar(select(Task).where(Task.id == task_uuid))
    if seed is None:
        raise SwarmError(ErrorCode.not_found)
    root = await _lock_root(session, seed.root_id)
    waiter_ids = await _waiter_task_ids(session, {task_uuid})
    rows = await _lock_task_rows(session, root, {task_uuid, *waiter_ids})
    task = rows[task_uuid]
    from swarmdeck.services.leases import _authorize_run_locked, _insert_checkpoint_locked

    run = await _authorize_run_locked(
        session, control, task, _uuid(run_id), run_token, allow_starting=False
    )
    _check_revision(task, expected_revision)
    if task.state != TaskState.running.value:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(task.revision))
    now = await _db_now(session)
    await _insert_checkpoint_locked(
        session,
        task,
        run,
        step_seq=None,
        summary_artifact_id=None,
        message_artifact_ids=[_uuid(value) for value in result.artifact_ids],
        wait_id=task.wait_id,
    )
    old_state = task.state
    task.state = (
        TaskState.failed.value if result_outcome == ResultOutcome.failed else TaskState.done.value
    )
    task.result_outcome = result_outcome.value
    task.result = result.model_dump(mode="json")
    task.artifact_ids = [_uuid(value) for value in result.artifact_ids]
    task.active_run_id = None
    task.resume_state = None
    task.revision += 1
    task.updated_at = now
    run.status = (
        RunStatus.failed.value if result_outcome == ResultOutcome.failed else RunStatus.finished.value
    )
    run.lease_state = "revoked"
    run.finished_at = now
    run.revision += 1
    await resources.begin_release_for_run(session, run.run_id)
    corr = None if correlation_id is None else _uuid(correlation_id)
    await _emit_task(
        session,
        "task.state_changed",
        task,
        payload={"from": old_state, "to": task.state, "reason": "finish"},
        correlation_id=corr,
        run_id=run.run_id,
    )
    await _emit_task(
        session,
        "task.finished",
        task,
        payload={"outcome": result_outcome.value, "artifact_ids": result.artifact_ids},
        correlation_id=corr,
        run_id=run.run_id,
    )
    await task_metrics.record_task_metrics(session, task, now=now)
    await session.flush()
    await _satisfy_waiters(session, control, rows, {task.id}, now=now, correlation_id=corr)
    await session.flush()
    return await _snapshot(session, task)


@database_errors
async def fail_task(
    session: AsyncSession,
    task_id: uuid.UUID | str,
    *,
    expected_revision: str,
    reason: str,
    correlation_id: uuid.UUID | str | None = None,
) -> TaskSnapshot:
    """Провал активной задачи по решению оркестратора (T18: `timeout`, `oom`, `error`) — без участия агента.

    Run отзывается, его ресурсный lease уходит в `releasing` (но не освобождается до подтверждения процесса), ожидающие
    родители получают терминальный исход ребёнка. Terminal не перезаписывается: не `starting`/`running` — конфликт.
    """
    reason_text = _text(reason)
    if not reason_text.strip():
        raise _invalid()
    result = TaskResult(
        summary="Задача остановлена оркестратором.",
        reason=reason_text,
        limitations=[],
        artifact_ids=[],
        test_result_ids=[],
    )
    control = await _lock_control(session)
    task_uuid = _uuid(task_id)
    seed = await session.scalar(select(Task).where(Task.id == task_uuid))
    if seed is None:
        raise SwarmError(ErrorCode.not_found)
    root = await _lock_root(session, seed.root_id)
    waiter_ids = await _waiter_task_ids(session, {task_uuid})
    rows = await _lock_task_rows(session, root, {task_uuid, *waiter_ids})
    task = rows[task_uuid]
    _check_revision(task, expected_revision)
    if task.state not in {TaskState.starting.value, TaskState.running.value}:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(task.revision))
    now = await _db_now(session)
    run_id = task.active_run_id
    old_state = task.state
    await _revoke_task_runs(session, [task], now=now)
    task.state = TaskState.failed.value
    task.result_outcome = ResultOutcome.failed.value
    task.result = result.model_dump(mode="json")
    task.artifact_ids = []
    task.resume_state = None
    task.revision += 1
    task.updated_at = now
    corr = None if correlation_id is None else _uuid(correlation_id)
    await _emit_task(
        session,
        "task.state_changed",
        task,
        payload={"from": old_state, "to": task.state, "reason": "orchestrator_failure"},
        correlation_id=corr,
        run_id=run_id,
    )
    await _emit_task(
        session,
        "task.finished",
        task,
        payload={"outcome": ResultOutcome.failed.value, "artifact_ids": []},
        correlation_id=corr,
        run_id=run_id,
    )
    await task_metrics.record_task_metrics(session, task, now=now)
    await session.flush()
    await _satisfy_waiters(session, control, rows, {task.id}, now=now, correlation_id=corr)
    await session.flush()
    return await _snapshot(session, task)


@database_errors
async def set_watchdog(
    session: AsyncSession,
    task_id: uuid.UUID | str,
    *,
    expected_revision: str,
    watchdog: Watchdog | str,
    correlation_id: uuid.UUID | str | None = None,
) -> TaskSnapshot:
    try:
        status = Watchdog(watchdog)
    except (ValueError, TypeError) as exc:
        raise _invalid() from exc
    await _lock_control(session)
    task_uuid = _uuid(task_id)
    root, rows = await _lock_task_tree(session, task_uuid)
    task = rows[task_uuid]
    _check_revision(task, expected_revision)
    if task.state in TERMINAL_TASK_STATES:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(task.revision))
    if task.watchdog != status.value:
        now = await _db_now(session)
        old_status = task.watchdog
        task.watchdog = status.value
        task.revision += 1
        task.updated_at = now
        await _emit_task(
            session,
            "task.watchdog_changed",
            task,
            payload={"from": old_status, "to": status.value},
            correlation_id=None if correlation_id is None else _uuid(correlation_id),
        )
    await session.flush()
    return await _snapshot(session, task)


@database_errors
async def release_reconciled_wait(session: AsyncSession, task_id: uuid.UUID | str, *, wait_id: uuid.UUID | str) -> bool:
    """Снять ожидание `reconciliation`, когда сверять больше нечего: задача возвращается в очередь и продолжит с чекпоинта.

    Вызывает служебный проход рабочего цикла (`recovery.release_reconciled`), который уже проверил, что операция сверена (или у
    ожидания нет настоящей операции, а запусков задачи не осталось). Здесь — повторная проверка под блокировками; при пауза-удержании
    ожидание остаётся (задачу вернёт снятие паузы), чтобы не обойти СТОП. False — условия не выполнены (гонка, повторный вызов)."""
    control = await _lock_control(session)
    root, rows = await _lock_task_tree(session, _uuid(task_id))
    task = rows[_uuid(task_id)]
    wait = await session.scalar(
        select(TaskWait).where(TaskWait.wait_id == _uuid(wait_id)).execution_options(populate_existing=True).with_for_update()
    )
    if (
        wait is None or wait.task_id != task.id or wait.satisfied or wait.reason != WaitReason.reconciliation.value
        or task.wait_id != wait.wait_id or task.state != TaskState.waiting.value or control.paused
    ):
        return False
    held = await session.scalar(select(func.count()).select_from(TaskHold).where(TaskHold.task_id == task.id))
    if held:
        return False
    now = await _db_now(session)
    wait.satisfied = True
    wait.satisfied_at = now
    task.state = TaskState.queued.value
    task.resume_state = None
    task.queued_at = now
    task.revision += 1
    task.updated_at = now
    await _emit_task(session, "task.wait_satisfied", task, payload={"wait_id": str(wait.wait_id)})
    await _emit_task(
        session, "task.state_changed", task,
        payload={"from": TaskState.waiting.value, "to": TaskState.queued.value, "reason": "reconciled"},
    )
    return True
