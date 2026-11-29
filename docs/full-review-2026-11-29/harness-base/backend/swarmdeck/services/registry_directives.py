"""Registry-specific durable intent, with a separate run-fenced consumer queue.

Receipt = queued intent; consumed = handed to the loop in a committed read.
Neither means applied. No filesystem or model effects occur here.
"""
from __future__ import annotations

import uuid
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.agent_registry import AgentRegistryEntry
from swarmdeck.core.models.core import AgentRun, CommandReceipt, Task
from swarmdeck.core.models.registry_directives import RegistryDirective
from swarmdeck.services import agent_registry, commands, harness_context, leases
from swarmdeck.services.common import db_now
from swarmdeck.services.runtime_roles import LOOP_ADAPTER_DIGEST, LOOP_ROLES
from swarmdeck.wire.enums import CommandStatus
from swarmdeck.wire.envelope import CommandResult
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time

KIND = "registry.directive"
ENTITY = "registry_directive"
# Exact adapter used by serve.py / InProcessActuator, not an arbitrary task ID.
LOOP_DIGEST = LOOP_ADAPTER_DIGEST


def _unsupported(reason: str) -> SwarmError:
    return SwarmError(ErrorCode.unsupported_feature, message=reason)


def _consumer(task: Task, run: AgentRun | None) -> bool:
    return (run is not None and task.role in LOOP_ROLES and not harness_context.is_harness(task.params)
            and isinstance(run.adapter, dict) and run.adapter.get("digest") == LOOP_DIGEST)


def _current(task: Task, run: AgentRun | None, now) -> bool:
    return (run is not None and run.task_id == task.id and task.active_run_id == run.run_id
            and task.run_epoch == run.run_epoch and task.state == "running"
            and run.status == "running" and run.lease_state == "active" and run.expires_at > now)


async def _target(session: AsyncSession, owner_id: uuid.UUID, agent_id: uuid.UUID, *, lock: bool = False):
    entry = await session.get(AgentRegistryEntry, agent_id)
    if entry is None:
        raise SwarmError(ErrorCode.not_found)
    if entry.task_id is None:
        raise _unsupported("runtime_no_directive_channel")
    task = await session.get(Task, entry.task_id, populate_existing=True)
    if task is None or task.created_by != owner_id:
        raise SwarmError(ErrorCode.not_found)
    if lock:
        # Shared with registry stop/legacy steer; includes control and tree root
        # before task/run, so cancellation never enters a reversed hierarchy.
        task = await agent_registry._lock_task_target(session, task.id)
        if task.created_by != owner_id:
            raise SwarmError(ErrorCode.not_found)
    run = None if task.active_run_id is None else await session.get(
        AgentRun, task.active_run_id, with_for_update=lock, populate_existing=True)
    entry = await session.get(AgentRegistryEntry, agent_id, with_for_update=lock, populate_existing=True)
    if entry.task_id != task.id:
        raise SwarmError(ErrorCode.state_conflict)
    return entry, task, run


async def capability(session: AsyncSession, *, owner_id: uuid.UUID, agent_id: uuid.UUID) -> dict[str, Any]:
    try:
        entry, task, run = await _target(session, owner_id, agent_id)
    except SwarmError as exc:
        if exc.code is ErrorCode.unsupported_feature:
            return {"supported": False, "reason": "runtime_no_directive_channel", "target": None}
        raise
    if entry.launch_method != "backend" or entry.pid is not None or not _consumer(task, run):
        return {"supported": False, "reason": "runtime_no_directive_channel", "target": None}
    if entry.status != "running" or not _current(task, run, await db_now(session)):
        return {"supported": False, "reason": "no_active_target_run", "target": None}
    return {"supported": True, "reason": None,
            "target": {"task_id": str(task.id), "run_id": str(run.run_id), "run_epoch": str(run.run_epoch)}}


def _payload(body: dict[str, Any]) -> tuple[uuid.UUID, uuid.UUID, int, str]:
    if not isinstance(body, dict) or set(body) != {"task_id", "run_id", "run_epoch", "text"}:
        raise SwarmError(ErrorCode.validation_error)
    try:
        if not isinstance(body["task_id"], str) or not isinstance(body["run_id"], str):
            raise ValueError
        tid, rid = uuid.UUID(body["task_id"]), uuid.UUID(body["run_id"])
        epoch = body["run_epoch"]
        if not isinstance(epoch, str) or not epoch.isascii() or not epoch.isdigit() or not 0 < int(epoch) < 2**63:
            raise ValueError
        note = agent_registry._text(body["text"], limit=agent_registry.MAX_STEER, field="text")
    except (ValueError, TypeError, AttributeError) as exc:
        raise SwarmError(ErrorCode.validation_error) from exc
    return tid, rid, int(epoch), note


async def dispatch(session: AsyncSession, *, owner_id: uuid.UUID, agent_id: uuid.UUID,
                   command_id: uuid.UUID, payload: dict[str, Any]):
    spec = commands.CommandSpec(principal_id=owner_id, principal_kind=commands.PrincipalKind.owner,
        command_kind=KIND, target_scope=f"registry:{agent_id}", target_id=str(agent_id),
        command_id=command_id, expected_revision=None, payload=payload, pinned=True)

    async def handle(s):
        task_id, run_id, epoch, note = _payload(payload)
        entry, task, run = await _target(s, owner_id, agent_id, lock=True)
        if entry.launch_method != "backend" or entry.pid is not None or not _consumer(task, run):
            raise _unsupported("runtime_no_directive_channel")
        now = await db_now(s)
        if (entry.status != "running" or not _current(task, run, now)
                or (task.id, run.run_id, run.run_epoch) != (task_id, run_id, epoch)):
            raise SwarmError(ErrorCode.stale_run)
        row = RegistryDirective(directive_id=uuid.uuid4(), owner_id=owner_id, command_id=command_id,
            agent_id=agent_id, task_id=task_id, run_id=run_id, run_epoch=epoch, text=note, created_at=now)
        s.add(row)
        entry.last_steer_at = entry.updated_at = now
        entry.revision += 1
        await s.flush()
        return commands.Outcome(status=CommandStatus.completed, entity_type=ENTITY, entity_id=row.directive_id,
            result={"agent_id": str(agent_id), "task_id": str(task_id), "run_id": str(run_id),
                    "run_epoch": str(epoch), "directive_id": str(row.directive_id), "delivery": "queued",
                    "applied": None})

    return await commands.execute(session, spec, handle)


def _receipt_matches(row: RegistryDirective, receipt: CommandReceipt | None) -> bool:
    if receipt is None or not receipt.pinned or receipt.state != "completed" or receipt.entity_type != ENTITY:
        return False
    response = receipt.response
    if not isinstance(response, dict) or not isinstance(response.get("result"), dict):
        return False
    result = response["result"]
    return (receipt.entity_id == row.directive_id and receipt.command_kind == KIND
            and receipt.target_scope == f"registry:{row.agent_id}"
            and receipt.principal_id == row.owner_id and receipt.command_id == row.command_id
            and all(result.get(k) == v for k, v in {
                "agent_id": str(row.agent_id), "task_id": str(row.task_id), "run_id": str(row.run_id),
                "run_epoch": str(row.run_epoch), "directive_id": str(row.directive_id)}.items()))


async def status(session: AsyncSession, *, owner_id: uuid.UUID, agent_id: uuid.UUID,
                 command_id: uuid.UUID) -> dict[str, Any]:
    # Scope is server-generated and retained even for rejected commands whose
    # savepoint created no queue row. Never reconstruct targets from live state.
    receipt = await session.scalar(select(CommandReceipt).where(
        CommandReceipt.principal_id == owner_id, CommandReceipt.command_id == command_id,
        CommandReceipt.command_kind == KIND, CommandReceipt.target_scope == f"registry:{agent_id}"))
    if receipt is None or not receipt.pinned:
        raise SwarmError(ErrorCode.not_found)
    try:
        saved = CommandResult.model_validate(receipt.response)
    except ValidationError as exc:
        raise SwarmError(ErrorCode.not_found) from exc
    if saved.command_id != str(command_id) or saved.status.value != receipt.state:
        raise SwarmError(ErrorCode.not_found)
    if saved.status is CommandStatus.rejected:
        if (saved.result is not None or saved.entity_ref is not None or saved.operation_id is not None
                or saved.event_id is not None or receipt.entity_id is not None or receipt.entity_type is not None
                or receipt.operation_id is not None):
            raise SwarmError(ErrorCode.not_found)
        return {"command_id": str(command_id), "agent_id": str(agent_id), "command_status": "rejected",
                "delivery": None, "task_id": None, "run_id": None, "run_epoch": None,
                "directive_id": None, "applied": None, "error_code": saved.error.code.value}
    if saved.status is not CommandStatus.completed:
        raise SwarmError(ErrorCode.not_found)
    row = await session.scalar(select(RegistryDirective).where(
        RegistryDirective.owner_id == owner_id, RegistryDirective.agent_id == agent_id,
        RegistryDirective.command_id == command_id))
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    delivery = "queued"
    if not _receipt_matches(row, receipt):
        delivery = "binding_unavailable"
    elif row.consumed_at is not None:
        delivery = "consumed"
    else:
        entry = await session.get(AgentRegistryEntry, agent_id)
        task = await session.get(Task, row.task_id)
        run = await session.get(AgentRun, row.run_id)
        if (entry is None or task is None or task.created_by != owner_id or entry.task_id != row.task_id
                or entry.status != "running" or not _consumer(task, run)
                or not _current(task, run, await db_now(session)) or task.run_epoch != row.run_epoch):
            delivery = "stale_target"
    return {"command_id": str(command_id), "directive_id": str(row.directive_id), "agent_id": str(agent_id),
            "task_id": str(row.task_id), "run_id": str(row.run_id), "run_epoch": str(row.run_epoch),
            "delivery": delivery, "applied": None, "command_status": "completed", "error_code": None,
            "consumed_at": None if row.consumed_at is None else format_time(row.consumed_at)}


async def consume(session: AsyncSession, *, task_id: uuid.UUID, run_id: uuid.UUID, run_token: str) -> str | None:
    # No registry work: preserve the legacy task-steer path without adding new
    # authority requirements to it. Registry rows are never drained by that path.
    pending = await session.scalar(select(RegistryDirective.directive_id).where(
        RegistryDirective.task_id == task_id, RegistryDirective.run_id == run_id,
        RegistryDirective.consumed_at.is_(None)).limit(1))
    if pending is None:
        return None
    # The token is trusted ServicePort context, never an owner request parameter.
    auth = await leases.authenticate_run(session, run_id=run_id, run_token=run_token)
    if auth.task_id != str(task_id):
        raise SwarmError(ErrorCode.stale_run)
    task = await session.get(Task, task_id)
    run = await session.get(AgentRun, run_id)
    if not _consumer(task, run):
        return None
    rows = list((await session.scalars(select(RegistryDirective).where(
        RegistryDirective.task_id == task_id, RegistryDirective.run_id == run_id,
        RegistryDirective.run_epoch == int(auth.run_epoch), RegistryDirective.consumed_at.is_(None))
        .order_by(RegistryDirective.created_at, RegistryDirective.directive_id))).all())
    if not rows:
        return None
    # Batch reads; invalid/missing bindings stay queued, never become ordinary task directives.
    entries = {r.agent_id: r for r in (await session.scalars(select(AgentRegistryEntry).where(
        AgentRegistryEntry.agent_id.in_({r.agent_id for r in rows})).order_by(AgentRegistryEntry.agent_id)
        .with_for_update())).all()}
    receipts = {r.command_id: r for r in (await session.scalars(select(CommandReceipt).where(
        CommandReceipt.principal_id == task.created_by, CommandReceipt.command_kind == KIND,
        CommandReceipt.command_id.in_([r.command_id for r in rows])))).all()}
    selected = []
    for row in rows:
        entry = entries.get(row.agent_id)
        if (entry is not None and entry.task_id == task_id and entry.status == "running"
                and entry.launch_method == "backend" and entry.pid is None
                and row.owner_id == task.created_by and _receipt_matches(row, receipts.get(row.command_id))):
            selected.append(row)
    if not selected:
        return None
    # Task/run locks from authenticate_run serialize concurrent consumers and run changes.
    now = await db_now(session)
    for row in selected:
        row.consumed_at = now
    await session.flush()
    return "[УКАЗАНИЯ ВЛАДЕЛЬЦА ИЗ РЕЕСТРА]\n" + "\n".join(f"- {row.text}" for row in selected)
