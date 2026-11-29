"""C01: fencing, short task-run leases, heartbeat and immutable checkpoints."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from datetime import timedelta

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.core import (
    AgentCheckpoint,
    AgentRun,
    LeaderLease,
    SystemControl,
    Task,
    TaskHold,
    TaskWait,
)
from swarmdeck.services import agent_names, events, readiness, resources, task_metrics
from swarmdeck.services.tasks import (
    _assert_descendants,
    _check_revision,
    _db_now,
    _emit_task,
    _invalid,
    _lock_control,
    _lock_root,
    _lock_task_rows,
    _lock_task_tree,
    _satisfy_waiters,
    _snapshot,
    _text,
    _uuid,
    _uuid_list,
    _waiter_task_ids,
    database_errors,
)
from swarmdeck.wire.c01_lease import AuthenticatedRun, HeartbeatResponse, StartedTaskRun
from swarmdeck.wire.c02_task import TaskResult, TaskSnapshot
from swarmdeck.wire.c12_resource import ResourceKind
from swarmdeck.wire.enums import (
    TERMINAL_TASK_STATES,
    LeaseState,
    ResultOutcome,
    RunStatus,
    TaskState,
    WaitReason,
    Watchdog,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import Digest, format_time, int_to_rev

# Повтор после потери аренды: те же числа, что в роевой очереди (`roy_control.queue`), чтобы
# поведение обеих очередей не расходилось без причины.
RETRY_DELAY_MINUTES = (1, 2)
MAX_LOST_RETRIES = len(RETRY_DELAY_MINUTES)


def _retry_delay_minutes(retry_count: int) -> int:
    return RETRY_DELAY_MINUTES[max(0, min(retry_count, len(RETRY_DELAY_MINUTES) - 1))]

_DIGEST_ADAPTER = TypeAdapter(Digest)
_LEASE_TTL = timedelta(seconds=60)
_LEADER_NAME = "orchestrator"


def _token_digest(token: str) -> str:
    if not isinstance(token, str) or not token or len(token) > 512:
        raise SwarmError(ErrorCode.stale_run)
    return "sha256:" + hashlib.sha256(token.encode("utf-8")).hexdigest()


def _stale_run() -> SwarmError:
    return SwarmError(ErrorCode.stale_run)


async def _authorize_run_locked(
    session: AsyncSession,
    control,
    task: Task,
    run_id: uuid.UUID,
    run_token: str,
    *,
    allow_starting: bool,
) -> AgentRun:
    run = await session.scalar(
        select(AgentRun)
        .where(AgentRun.run_id == run_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if run is None or run.task_id != task.id:
        raise _stale_run()
    expected_hash = _token_digest(run_token)
    if not hmac.compare_digest(run.token_hash.encode("ascii"), expected_hash.encode("ascii")):
        raise _stale_run()
    if not control.dispatch_ready:
        raise SwarmError(ErrorCode.authority_unavailable)
    if control.paused:
        raise _stale_run()
    held = await session.scalar(
        select(func.count()).select_from(TaskHold).where(TaskHold.task_id == task.id)
    )
    now = await _db_now(session)
    if (
        held
        or task.active_run_id != run.run_id
        or task.run_epoch != run.run_epoch
        or run.lease_state != LeaseState.active.value
        or run.expires_at <= now
        or run.stop_epoch != control.stop_epoch
        or run.restore_epoch != control.restore_epoch
    ):
        raise _stale_run()
    if allow_starting:
        allowed_status = {RunStatus.starting.value, RunStatus.running.value}
        allowed_task_states = {TaskState.starting.value, TaskState.running.value}
    else:
        allowed_status = {RunStatus.running.value}
        allowed_task_states = {TaskState.running.value}
    if run.status not in allowed_status or task.state not in allowed_task_states:
        raise _stale_run()
    leader = await session.scalar(
        select(LeaderLease)
        .where(
            LeaderLease.name == _LEADER_NAME,
            LeaderLease.holder_id == run.holder_id,
            LeaderLease.leader_epoch == run.leader_epoch,
            LeaderLease.expires_at > func.clock_timestamp(),
        )
        .with_for_update(read=True)
    )
    if leader is None:
        raise _stale_run()
    return run


async def _insert_checkpoint_locked(
    session: AsyncSession,
    task: Task,
    run: AgentRun,
    *,
    step_seq: int | None,
    summary_artifact_id: uuid.UUID | None,
    message_artifact_ids: list[uuid.UUID] | None = None,
    completed_operation_ids: list[uuid.UUID] | None = None,
    pending_operation_ids: list[uuid.UUID] | None = None,
    child_task_ids: list[uuid.UUID] | None = None,
    wait_id: uuid.UUID | None = None,
) -> AgentCheckpoint:
    if step_seq is None:
        step_seq = await session.scalar(
            select(func.coalesce(func.max(AgentCheckpoint.step_seq), -1) + 1).where(
                AgentCheckpoint.run_id == run.run_id
            )
        )
    if type(step_seq) is not int or step_seq < 0:
        raise _invalid()
    prompt_bundle = run.prompt_bundle or {}
    adapter = run.adapter or {}
    try:
        prompt_bundle_id = uuid.UUID(str(prompt_bundle["prompt_bundle_id"]))
        adapter_digest = _DIGEST_ADAPTER.validate_python(adapter["digest"])
    except (KeyError, TypeError, ValueError, ValidationError) as exc:
        raise SwarmError(ErrorCode.authority_unavailable) from exc
    completed = list(completed_operation_ids or [])
    pending = list(pending_operation_ids or [])
    if len(completed) != len(set(completed)) or len(pending) != len(set(pending)):
        raise _invalid()
    if set(completed).intersection(pending):
        raise _invalid()
    message_ids = list(message_artifact_ids or [])
    child_ids = list(child_task_ids or [])
    for values in (completed, pending, message_ids, child_ids):
        if len(values) != len(set(values)):
            raise _invalid()
    checkpoint = AgentCheckpoint(
        run_id=run.run_id,
        step_seq=step_seq,
        checkpoint_id=uuid.uuid4(),
        task_id=task.id,
        task_revision=task.revision,
        prompt_bundle_id=prompt_bundle_id,
        adapter_digest=adapter_digest,
        summary_artifact_id=summary_artifact_id,
        message_artifact_ids=message_ids,
        completed_operation_ids=completed,
        pending_operation_ids=pending,
        child_task_ids=child_ids,
        wait_id=wait_id,
        created_at=await _db_now(session),
    )
    session.add(checkpoint)
    await session.flush()
    return checkpoint


@database_errors
async def start_task(
    session: AsyncSession,
    task_id: uuid.UUID | str,
    *,
    expected_revision: str,
    holder_id: uuid.UUID | str,
    prompt_bundle_id: uuid.UUID | str,
    adapter_digest: str,
    capabilities: list[str] | tuple[str, ...] = (),
    policy_revision: int = 1,
    correlation_id: uuid.UUID | str | None = None,
    leader_epoch: int | None = None,
) -> StartedTaskRun:
    try:
        holder_uuid = _uuid(holder_id)
        prompt_uuid = _uuid(prompt_bundle_id)
        adapter_hash = _DIGEST_ADAPTER.validate_python(adapter_digest)
    except (ValueError, TypeError, ValidationError) as exc:
        raise _invalid() from exc
    if type(policy_revision) is not int or policy_revision < 1:
        raise _invalid()
    if not isinstance(capabilities, (list, tuple)) or any(
        not isinstance(value, str) or not value for value in capabilities
    ):
        raise _invalid()
    capability_set = sorted(set(capabilities))
    control = await _lock_control(session)
    task_uuid = _uuid(task_id)
    root, rows = await _lock_task_tree(session, task_uuid)
    task = rows[task_uuid]
    _check_revision(task, expected_revision)
    if control.paused:
        raise SwarmError(ErrorCode.system_paused)
    if not control.dispatch_ready:
        raise SwarmError(ErrorCode.authority_unavailable)
    await readiness.require_ready(session, lock=True)  # старое доказательство сети = 0 запусков (C14, Q14)
    if task.state != TaskState.queued.value or task.active_run_id is not None:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(task.revision))
    holds = await session.scalar(
        select(func.count()).select_from(TaskHold).where(TaskHold.task_id == task.id)
    )
    if holds:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(task.revision))
    wait = await session.scalar(
        select(TaskWait).where(TaskWait.wait_id == task.wait_id) if task.wait_id else select(TaskWait).where(False)
    )
    if wait is not None and not wait.satisfied:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(task.revision))
    ceiling = (task.params or {}).get("capability_ceiling")
    if ceiling is not None and not set(capability_set).issubset(ceiling):
        from dontdo.guards.base import GuardViolation
        from dontdo.guards.spawn import validate_spawn
        from swarmdeck.wire.errors import error_from_guard

        try:
            validate_spawn(
                role=task.role,
                parent_capabilities=ceiling,
                child_capabilities=capability_set,
            )
        except GuardViolation as exc:
            raise error_from_guard(exc) from exc
    now = await _db_now(session)
    leader_conditions = [
        LeaderLease.name == _LEADER_NAME,
        LeaderLease.holder_id == holder_uuid,
        LeaderLease.expires_at > now,
    ]
    if leader_epoch is not None:  # тот же holder, но с прежней эпохой (завис, потерял lease и вернулся) — не лидер
        leader_conditions.append(LeaderLease.leader_epoch == leader_epoch)
    leader = await session.scalar(select(LeaderLease).where(*leader_conditions).with_for_update(read=True))
    if leader is None:
        raise SwarmError(ErrorCode.authority_unavailable)
    active = await session.scalar(
        select(AgentRun.run_id)
        .where(AgentRun.task_id == task.id, AgentRun.lease_state == LeaseState.active.value)
        .limit(1)
    )
    stopping = await session.scalar(
        select(AgentRun.run_id)
        .where(
            AgentRun.task_id == task.id,
            AgentRun.status == RunStatus.stopping.value,
            AgentRun.finished_at.is_(None),
        )
        .limit(1)
    )
    if active is not None or stopping is not None:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(task.revision))
    attempt_no = await session.scalar(
        select(func.coalesce(func.max(AgentRun.attempt_no), 0) + 1).where(AgentRun.task_id == task.id)
    )
    run_id_new = uuid.uuid4()
    # ресурс резервируется ДО запуска; нет места или метрик — resource_wait, задача остаётся в очереди
    await resources.reserve(
        session, kind=ResourceKind.executor, task_id=task.id, run_id=run_id_new
    )
    lease_id = uuid.uuid4()
    run_epoch = task.run_epoch + 1
    run_token = secrets.token_urlsafe(32)
    token_hash = _token_digest(run_token)
    expires_at = now + _LEASE_TTL
    run = AgentRun(
        run_id=run_id_new,
        task_id=task.id,
        attempt_no=attempt_no,
        lease_id=lease_id,
        holder_id=holder_uuid,
        status=RunStatus.starting.value,
        lease_state=LeaseState.active.value,
        revision=1,
        run_epoch=run_epoch,
        leader_epoch=leader.leader_epoch,
        stop_epoch=control.stop_epoch,
        restore_epoch=control.restore_epoch,
        policy_revision=policy_revision,
        capabilities=capability_set,
        token_hash=token_hash,
        issued_at=now,
        expires_at=expires_at,
        last_heartbeat_at=None,
        physical_ref=None,
        adapter={"digest": adapter_hash},
        prompt_bundle={"prompt_bundle_id": str(prompt_uuid)},
        finished_at=None,
    )
    session.add(run)
    await agent_names.assign(session, task.id, task.role, run_id=run_id_new)
    old_state = task.state
    task.state = TaskState.starting.value
    task.active_run_id = run_id_new
    task.run_now_at = None  # метка «запустить сейчас» исполнена
    task.retry_after = None  # пауза backoff исполнена: следующая потеря аренды поставит новую
    task.run_epoch = run_epoch
    task.revision += 1
    task.updated_at = now
    await session.flush()
    await _emit_task(
        session,
        "task.state_changed",
        task,
        payload={"from": old_state, "to": TaskState.starting.value, "reason": "dispatch"},
        correlation_id=None if correlation_id is None else _uuid(correlation_id),
        run_id=run_id_new,
    )
    return StartedTaskRun(
        task_id=str(task.id),
        run_id=str(run_id_new),
        lease_id=str(lease_id),
        run_epoch=int_to_rev(run_epoch),
        lease_expires_at=format_time(expires_at),
        run_token=run_token,
    )


@database_errors
async def heartbeat(session: AsyncSession, run_token: str) -> HeartbeatResponse:
    token_hash = _token_digest(run_token)
    candidates = (
        await session.scalars(
            select(AgentRun)
            .where(AgentRun.token_hash == token_hash)
            .order_by(AgentRun.run_id)
            .limit(2)
        )
    ).all()
    if len(candidates) != 1:
        raise _stale_run()
    candidate = candidates[0]
    control = await _lock_control(session)
    root, rows = await _lock_task_tree(session, candidate.task_id)
    task = rows[candidate.task_id]
    run = await _authorize_run_locked(
        session, control, task, candidate.run_id, run_token, allow_starting=True
    )
    now = await _db_now(session)
    old_state = task.state
    run.expires_at = now + _LEASE_TTL
    run.last_heartbeat_at = now
    run.revision += 1
    if task.state == TaskState.starting.value:
        task.state = TaskState.running.value
        task.updated_at = now
        run.status = RunStatus.running.value
        await _emit_task(
            session,
            "task.state_changed",
            task,
            payload={"from": old_state, "to": TaskState.running.value, "reason": "heartbeat"},
            run_id=run.run_id,
        )
    if task.watchdog == Watchdog.hung.value:
        task.watchdog = Watchdog.ok.value
        task.revision += 1
        task.updated_at = now
        await _emit_task(
            session,
            "task.watchdog_changed",
            task,
            payload={"from": Watchdog.hung.value, "to": Watchdog.ok.value},
            run_id=run.run_id,
        )
    await session.flush()
    return HeartbeatResponse(
        lease_expires_at=format_time(run.expires_at),
        task_revision=int_to_rev(task.revision),
        run_epoch=int_to_rev(run.run_epoch),
        stop_epoch=int_to_rev(control.stop_epoch),
    )


@database_errors
async def identify_token(session: AsyncSession, run_token: str) -> tuple[uuid.UUID, uuid.UUID]:
    """Личность по токену БЕЗ проверки активности lease: (run_id, task_id).

    Нужна, чтобы повтор команды после отзыва lease (потерянный ответ finish) получил сохранённый результат
    по квитанции C03. Эффекты по-прежнему проверяет сервис под блокировкой — этим токен ничего не разрешает.
    """
    token_hash = _token_digest(run_token)
    rows = (
        await session.execute(
            select(AgentRun.run_id, AgentRun.task_id, AgentRun.token_hash)
            .where(AgentRun.token_hash == token_hash)
            .limit(2)
        )
    ).all()
    if len(rows) != 1 or not hmac.compare_digest(
        rows[0].token_hash.encode("ascii"), token_hash.encode("ascii")
    ):
        raise _stale_run()
    return rows[0].run_id, rows[0].task_id


@database_errors
async def authenticate_token(session: AsyncSession, run_token: str) -> AuthenticatedRun:
    """Аутентификация агента только по токену: run находится по хэшу, затем обычная проверка lease."""
    token_hash = _token_digest(run_token)
    found = (
        await session.scalars(
            select(AgentRun.run_id).where(AgentRun.token_hash == token_hash).limit(2)
        )
    ).all()
    if len(found) != 1:
        raise _stale_run()
    return await authenticate_run(session, run_id=found[0], run_token=run_token)


@database_errors
async def authenticate_run(
    session: AsyncSession,
    *,
    run_id: uuid.UUID | str,
    run_token: str,
    require_network_ready: bool = False,
) -> AuthenticatedRun:
    run_uuid = _uuid(run_id)
    seed = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_uuid))
    if seed is None:
        raise _stale_run()
    control = await _lock_control(session)
    root, rows = await _lock_task_tree(session, seed.task_id)
    task = rows[seed.task_id]
    run = await _authorize_run_locked(
        session, control, task, run_uuid, run_token, allow_starting=False
    )
    if require_network_ready:
        await readiness.require_ready(session)  # исходящая работа (шлюз, инструменты) — только при свежей готовности сети
    return AuthenticatedRun(
        run_id=str(run.run_id),
        task_id=str(task.id),
        task_revision=int_to_rev(task.revision),
        run_epoch=int_to_rev(run.run_epoch),
        leader_epoch=int_to_rev(run.leader_epoch),
        stop_epoch=int_to_rev(run.stop_epoch),
        restore_epoch=int_to_rev(run.restore_epoch),
        capabilities=list(run.capabilities),
        lease_expires_at=format_time(run.expires_at),
        status=run.status,
    )


@database_errors
async def revoke_lease(session: AsyncSession, run_id: uuid.UUID | str) -> bool:
    run_uuid = _uuid(run_id)
    seed = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_uuid))
    if seed is None:
        raise SwarmError(ErrorCode.not_found)
    await _lock_control(session)
    root, rows = await _lock_task_tree(session, seed.task_id)
    task = rows[seed.task_id]
    run = await session.scalar(
        select(AgentRun)
        .where(AgentRun.run_id == run_uuid)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if run is None or run.task_id != task.id:
        raise _stale_run()
    if run.lease_state != LeaseState.active.value:
        return False
    run.lease_state = LeaseState.revoked.value
    if run.status in {RunStatus.starting.value, RunStatus.running.value}:
        run.status = RunStatus.stopping.value
    run.revision += 1
    await resources.begin_release_for_run(session, run.run_id)
    await _emit_task(
        session,
        "task.run_revoked",
        task,
        payload={"run_id": str(run.run_id)},
        run_id=run.run_id,
    )
    return True


@database_errors
async def confirm_run_stopped(
    session: AsyncSession,
    run_id: uuid.UUID | str,
    *,
    expected_revision: str | None = None,
) -> None:
    run_uuid = _uuid(run_id)
    seed = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_uuid))
    if seed is None:
        raise SwarmError(ErrorCode.not_found)
    await _lock_control(session)
    root, rows = await _lock_task_tree(session, seed.task_id)
    task = rows[seed.task_id]
    run = await session.scalar(
        select(AgentRun)
        .where(AgentRun.run_id == run_uuid)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if run is None or run.task_id != task.id:
        raise _stale_run()
    if run.status != RunStatus.stopping.value:
        raise SwarmError(ErrorCode.state_conflict)
    now = await _db_now(session)
    if task.active_run_id == run.run_id:
        if expected_revision is None:
            raise _invalid()
        _check_revision(task, expected_revision)
        task.active_run_id = None
        if task.state in {TaskState.starting.value, TaskState.running.value}:
            task.state = TaskState.queued.value
            task.resume_state = None
            task.queued_at = now
        task.revision += 1
        task.updated_at = now
    run.status = RunStatus.cancelled.value
    run.lease_state = LeaseState.revoked.value
    run.finished_at = now
    run.revision += 1
    await resources.begin_release_for_run(session, run.run_id)
    await _emit_task(
        session,
        "task.run_drained",
        task,
        payload={"run_id": str(run.run_id)},
        run_id=run.run_id,
    )


@database_errors
async def recover_lost_run(
    session: AsyncSession,
    run_id: uuid.UUID | str,
    *,
    expected_revision: str,
    operation_id: uuid.UUID | str | None = None,
    correlation_id: uuid.UUID | str | None = None,
) -> TaskSnapshot:
    """ORCH-08: контейнер активного запуска исчез (reboot, падение), подтверждено сверкой. Запуск закрывается как `lost`, ресурс
    уходит в освобождение. Задача: без неоднозначных внешних действий — обратно в очередь (продолжит с чекпоинта), иначе —
    ждёт сверки `reconciliation` по этой операции (слепого повтора нет, → п. B30)."""
    run_uuid = _uuid(run_id)
    operation_uuid = None if operation_id is None else _uuid(operation_id)
    seed = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_uuid))
    if seed is None:
        raise SwarmError(ErrorCode.not_found)
    corr = None if correlation_id is None else _uuid(correlation_id)
    await _lock_control(session)
    root, rows = await _lock_task_tree(session, seed.task_id)
    task = rows[seed.task_id]
    _check_revision(task, expected_revision)
    run = await session.scalar(
        select(AgentRun).where(AgentRun.run_id == run_uuid).execution_options(populate_existing=True).with_for_update()
    )
    if (
        run is None
        or run.task_id != task.id
        or task.active_run_id != run.run_id
        or run.finished_at is not None
        or run.status not in {RunStatus.starting.value, RunStatus.running.value, RunStatus.stopping.value}
        or task.state not in {TaskState.starting.value, TaskState.running.value}
    ):
        raise _stale_run()
    now = await _db_now(session)
    old_state = task.state
    run.lease_state = LeaseState.revoked.value
    run.status = RunStatus.lost.value
    run.finished_at = now
    run.revision += 1
    await resources.begin_release_for_run(session, run.run_id)
    task.active_run_id = None
    task.resume_state = None
    if operation_uuid is None:
        # Потеря аренды — не вина задачи, но и не повод выдавать её немедленно: плохо падающая
        # задача крутилась бы без остановки. Пауза 1 и 2 минуты, затем `failed` (как в роевой очереди).
        task.retry_count += 1
        if task.retry_count <= MAX_LOST_RETRIES:
            task.state = TaskState.queued.value
            task.queued_at = now
            task.retry_after = now + timedelta(minutes=_retry_delay_minutes(task.retry_count - 1))
        else:
            task.state = TaskState.failed.value
            task.retry_after = None
            task.result_outcome = ResultOutcome.failed.value
            task.result = {"reason": "lost_lease_retries_exhausted", "retries": task.retry_count}
            await task_metrics.record_task_metrics(session, task, now=now)
    else:
        wait_id = uuid.uuid4()
        generation = task.wait_generation + 1
        task.wait_id = wait_id
        task.wait_generation = generation
        task.state = TaskState.waiting.value
        session.add(
            TaskWait(
                wait_id=wait_id,
                task_id=task.id,
                generation=generation,
                reason=WaitReason.reconciliation.value,
                question_id=None,
                question=None,
                choices=[],
                answer=None,
                completion_policy=None,
                operation_id=operation_uuid,
                checkpoint_artifact_id=None,
                satisfied=False,
                created_at=now,
                satisfied_at=None,
            )
        )
    task.revision += 1
    task.updated_at = now
    await _emit_task(
        session,
        "task.state_changed",
        task,
        payload={"from": old_state, "to": task.state, "reason": "run_lost"},
        correlation_id=corr,
        run_id=run.run_id,
    )
    await session.flush()
    return await _snapshot(session, task)


@database_errors
async def record_checkpoint(
    session: AsyncSession,
    *,
    run_id: uuid.UUID | str,
    run_token: str,
    expected_revision: str,
    step_seq: int | None = None,
    summary_artifact_id: uuid.UUID | str | None = None,
    message_artifact_ids: list[uuid.UUID | str] | tuple[uuid.UUID | str, ...] = (),
    completed_operation_ids: list[uuid.UUID | str] | tuple[uuid.UUID | str, ...] = (),
    pending_operation_ids: list[uuid.UUID | str] | tuple[uuid.UUID | str, ...] = (),
    child_task_ids: list[uuid.UUID | str] | tuple[uuid.UUID | str, ...] = (),
    wait_id: uuid.UUID | str | None = None,
) -> uuid.UUID:
    run_uuid = _uuid(run_id)
    seed = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_uuid))
    if seed is None:
        raise _stale_run()
    children = _uuid_list(child_task_ids)
    control = await _lock_control(session)
    root, rows = await _lock_task_tree(session, seed.task_id, children)
    task = rows[seed.task_id]
    run = await _authorize_run_locked(
        session, control, task, run_uuid, run_token, allow_starting=False
    )
    _check_revision(task, expected_revision)
    if children:
        await _assert_descendants(session, task.id, children)
    wait_uuid = None if wait_id is None else _uuid(wait_id)
    if wait_uuid is not None:
        if task.wait_id != wait_uuid:
            raise SwarmError(ErrorCode.validation_error)
        wait_row = await session.scalar(
            select(TaskWait).where(TaskWait.wait_id == wait_uuid, TaskWait.task_id == task.id)
        )
        if wait_row is None:
            raise SwarmError(ErrorCode.validation_error)
    checkpoint = await _insert_checkpoint_locked(
        session,
        task,
        run,
        step_seq=step_seq,
        summary_artifact_id=(
            None if summary_artifact_id is None else _uuid(summary_artifact_id)
        ),
        message_artifact_ids=_uuid_list(message_artifact_ids),
        completed_operation_ids=_uuid_list(completed_operation_ids),
        pending_operation_ids=_uuid_list(pending_operation_ids),
        child_task_ids=children,
        wait_id=wait_uuid,
    )
    await events.emit(
        session,
        events.DomainEvent(
            event_type="task.checkpoint_recorded",
            entity_type="task",
            entity_id=task.id,
            entity_revision=task.revision,
            correlation_id=uuid.uuid4(),
            payload={"checkpoint_id": str(checkpoint.checkpoint_id), "step_seq": str(checkpoint.step_seq)},
            task_id=task.id,
            run_id=run.run_id,
        ),
    )
    return checkpoint.checkpoint_id


@database_errors
async def record_start_outcome(
    session: AsyncSession,
    task_id: uuid.UUID | str,
    *,
    run_id: uuid.UUID | str,
    expected_revision: str,
    outcome: str,
    reason: str | None = None,
    operation_id: uuid.UUID | str | None = None,
    correlation_id: uuid.UUID | str | None = None,
) -> TaskSnapshot:
    if outcome not in {"not_started", "failed", "unknown"}:
        raise _invalid()
    failure_result = None
    if outcome == "failed":
        if not isinstance(reason, str) or not reason.strip():
            raise _invalid()
        failure_result = TaskResult(
            summary="Запуск не выполнен.",
            reason=_text(reason),
            limitations=[],
            artifact_ids=[],
            test_result_ids=[],
        )
    operation_uuid = None
    if outcome == "unknown":
        if operation_id is None:
            raise _invalid()
        operation_uuid = _uuid(operation_id)
    task_uuid = _uuid(task_id)
    run_uuid = _uuid(run_id)
    corr = None if correlation_id is None else _uuid(correlation_id)
    control = await _lock_control(session)
    seed = await session.scalar(select(Task).where(Task.id == task_uuid))
    if seed is None:
        raise SwarmError(ErrorCode.not_found)
    root = await _lock_root(session, seed.root_id)
    waiter_ids = await _waiter_task_ids(session, {task_uuid})
    rows = await _lock_task_rows(session, root, {task_uuid, *waiter_ids})
    task = rows[task_uuid]
    _check_revision(task, expected_revision)
    run = await session.scalar(
        select(AgentRun)
        .where(AgentRun.run_id == run_uuid)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if (
        run is None
        or run.task_id != task.id
        or task.active_run_id != run.run_id
        or task.run_epoch != run.run_epoch
        or task.state != TaskState.starting.value
        or run.status != RunStatus.starting.value
        or run.lease_state != LeaseState.active.value
        or run.stop_epoch != control.stop_epoch
        or run.restore_epoch != control.restore_epoch
        or control.paused
    ):
        raise _stale_run()
    # исход запуска записывает лидер, который его начал: смена лидера или истёкший лизинг — fail closed
    leader = await session.scalar(
        select(LeaderLease).where(LeaderLease.name == _LEADER_NAME).with_for_update(read=True)
    )
    if leader is None or leader.expires_at <= await _db_now(session):
        raise SwarmError(ErrorCode.authority_unavailable)
    if leader.holder_id != run.holder_id or leader.leader_epoch != run.leader_epoch:
        raise _stale_run()
    now = await _db_now(session)
    old_state = task.state
    run.lease_state = LeaseState.revoked.value
    run.revision += 1
    await resources.begin_release_for_run(session, run.run_id)
    task.active_run_id = None
    if outcome == "not_started":
        task.state = TaskState.queued.value
        task.queued_at = now
        run.status = RunStatus.failed.value
        run.finished_at = now
    elif outcome == "failed":
        task.state = TaskState.failed.value
        task.result_outcome = ResultOutcome.failed.value
        task.result = failure_result.model_dump(mode="json")
        run.status = RunStatus.failed.value
        run.finished_at = now
        await task_metrics.record_task_metrics(session, task, now=now)
    else:
        wait_id = uuid.uuid4()
        generation = task.wait_generation + 1
        task.wait_id = wait_id
        task.wait_generation = generation
        task.state = TaskState.waiting.value
        session.add(
            TaskWait(
                wait_id=wait_id,
                task_id=task.id,
                generation=generation,
                reason=WaitReason.reconciliation.value,
                question_id=None,
                question=None,
                choices=[],
                answer=None,
                completion_policy=None,
                operation_id=operation_uuid,
                checkpoint_artifact_id=None,
                satisfied=False,
                created_at=now,
                satisfied_at=None,
            )
        )
        run.status = RunStatus.stopping.value
        run.finished_at = None
    task.resume_state = None
    task.revision += 1
    task.updated_at = now
    await _emit_task(
        session,
        "task.state_changed",
        task,
        payload={"from": old_state, "to": task.state, "reason": f"launch_{outcome}"},
        correlation_id=corr,
        run_id=run.run_id,
    )
    await session.flush()
    if task.state in TERMINAL_TASK_STATES:
        await _satisfy_waiters(session, control, rows, {task.id}, now=now, correlation_id=corr)
    await session.flush()
    return await _snapshot(session, task)


async def is_run_active(session: AsyncSession, run_token: str) -> bool:
    """Быстрая проверка без блокировок и записи: запуск ещё действует (не отозван, нет паузы, СТОП или удержаний).

    Продление lease делает `heartbeat`; эта проверка нужна, чтобы «Стоп» и «Пауза» прерывали идущий вызов модели за секунду."""
    candidates = (await session.scalars(select(AgentRun).where(AgentRun.token_hash == _token_digest(run_token)).limit(2))).all()
    if len(candidates) != 1:
        return False
    run = candidates[0]
    task = await session.get(Task, run.task_id, populate_existing=True)
    control = await session.scalar(select(SystemControl).where(SystemControl.id == 1).execution_options(populate_existing=True))
    if task is None or control is None or control.paused or not control.dispatch_ready:
        return False
    held = await session.scalar(select(func.count()).select_from(TaskHold).where(TaskHold.task_id == task.id))
    return not (
        held or task.active_run_id != run.run_id or task.run_epoch != run.run_epoch or run.lease_state != LeaseState.active.value
        or run.stop_epoch != control.stop_epoch or run.restore_epoch != control.restore_epoch
        or task.state not in (TaskState.starting.value, TaskState.running.value)
    )
