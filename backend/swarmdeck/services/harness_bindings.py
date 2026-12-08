"""Internal durable harness receipts on existing AgentRun.adapter, not a scheduler.

Caller owns transaction and authenticated owner/server context. Run tokens are used
only by C01 authorization, never stored. No public route or physical-status mutation.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictInt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards import harness_workspace as guard
from swarmdeck.core.models.core import AgentRun
from swarmdeck.core.models.roy_control import RoyNode
from swarmdeck.core.models.royal import ChatSession
from swarmdeck.services.leases import _authorize_run_locked
from swarmdeck.services.tasks import _lock_control, _lock_task_tree, _uuid
from swarmdeck.services.workspace_revisions import lock_active_revision
from swarmdeck.wire.errors import SwarmError
from swarmdeck.wire.types import ID

NAMESPACE = "harness_binding_v1"
_ENDED_RUN = ("finished", "failed", "cancelled", "lost")


class BindingError(ValueError):
    """Fail closed; no identifiers, secrets or paths in errors."""


class InvalidContextBinding(BindingError):
    """The submitted owner, authority or context contradicts admission."""


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    owner_id: ID
    server_id: ID
    task_id: ID
    run_id: ID
    chat_session_id: ID
    runtime_session_id: ID
    workspace_ref: ID
    workspace_revision: str = Field(pattern=r"^[A-Za-z0-9._-]{1,128}$")
    attempt_no: StrictInt = Field(ge=1, le=2**31 - 1)
    run_epoch: StrictInt = Field(ge=1, le=2**63 - 1)
    lease_id: ID
    stop_epoch: StrictInt = Field(ge=0, le=2**63 - 1)
    restore_epoch: StrictInt = Field(ge=0, le=2**63 - 1)


class Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    binding: Binding
    receipt_id: ID | None = None
    state: Literal["bound", "execution_unknown", "quiescent"] = "bound"
    physical_ack_id: ID | None = None


def _read(run: AgentRun) -> Receipt | None:
    data = (run.adapter or {}).get(NAMESPACE)
    if data is None:
        return None
    try:
        receipt = Receipt.model_validate(data)
        if ((receipt.state == "bound") != (receipt.receipt_id is None)
                or (receipt.state == "quiescent") != (receipt.physical_ack_id is not None)):
            raise ValueError
        return receipt
    except ValueError:
        raise BindingError("invalid stored receipt") from None


def _write(run: AgentRun, receipt: Receipt) -> None:
    # JSONB mutations must replace the dict; preserve other runtime adapter keys.
    run.adapter = {**deepcopy(run.adapter or {}), NAMESPACE: receipt.model_dump(mode="json")}


async def _locked(session: AsyncSession, b: Binding, *, owner_id: str, server_id: str):
    b = Binding.model_validate(b.model_dump())
    if (b.owner_id, b.server_id) != (owner_id, server_id):
        raise BindingError("owner or server mismatch")
    control = await _lock_control(session)
    root, rows = await _lock_task_tree(session, _uuid(b.task_id))
    if str(root.created_by) != owner_id:
        raise InvalidContextBinding("owner mismatch")
    task = rows[_uuid(b.task_id)]
    run = await session.scalar(select(AgentRun).where(AgentRun.run_id == _uuid(b.run_id))
                               .execution_options(populate_existing=True).with_for_update())
    if run is None or run.task_id != task.id:
        raise BindingError("unknown run")
    if (run.attempt_no, str(run.lease_id), run.run_epoch, run.stop_epoch, run.restore_epoch) != (
            b.attempt_no, b.lease_id, b.run_epoch, b.stop_epoch, b.restore_epoch):
        raise BindingError("stale fence")
    chat = await session.scalar(select(ChatSession).where(ChatSession.id == _uuid(b.chat_session_id))
                                .with_for_update(read=True))
    if chat is None or str(chat.created_by) != owner_id:
        raise InvalidContextBinding("chat owner mismatch")
    if b.workspace_ref != b.task_id:
        # Existing loop/sandbox bootstrap assigns task.id as workspace_ref.
        raise InvalidContextBinding("unsupported workspace authority")
    _admitted_context(task, b)
    return control, task, run


def _admitted_context(task, b: Binding) -> bool:
    """True, если Task несёт `harness_v1`; тогда binding обязан совпасть с записанным admission контекстом.

    Задача без namespace (старые opaque binding) не переосмысливается. Эта проверка не зависит от живого
    состояния узла и ревизии, поэтому годится и для recover/acknowledge_quiescence.
    """
    params = task.params
    if not isinstance(params, dict) or "harness_v1" not in params:
        return False
    context = params["harness_v1"]
    if not isinstance(context, dict) or context.get("execution") != "harness":
        raise InvalidContextBinding("harness context missing")
    if (context.get("server_id"), context.get("chat_session_id"), context.get("workspace_revision")) != (
            b.server_id, b.chat_session_id, b.workspace_revision):
        raise InvalidContextBinding("binding does not match admitted context")
    return True


async def _check_admitted_context(session: AsyncSession, task, b: Binding, *, owner_id: str) -> None:
    """Только для путей, создающих/запускающих исполнение (bind, begin_execution).

    server_id — UUID RoyNode владельца (enabled/active), workspace_revision — активная ревизия того же
    владельца и узла. recover/acknowledge_quiescence это НЕ проверяют: отключённый узел не должен лишать
    владельца возможности подтвердить физическую остановку. Блокировки: node (S) → upload (S).
    """
    if not _admitted_context(task, b):
        return
    node = await session.scalar(select(RoyNode.node_id).where(
        RoyNode.node_id == _uuid(b.server_id), RoyNode.owner_id == _uuid(owner_id),
        RoyNode.enabled.is_(True), RoyNode.approval_state == "active").with_for_update(read=True))
    if node is None:
        raise BindingError("server unavailable")
    if guard.parse_registry_ref(b.workspace_revision) is None:
        raise BindingError("workspace revision is not a registry reference")
    try:
        await lock_active_revision(session, owner_id=_uuid(owner_id), node_id=node, ref=b.workspace_revision)
    except SwarmError:
        raise BindingError("workspace revision unavailable") from None


def _matching(run: AgentRun, b: Binding) -> Receipt:
    receipt = _read(run)
    if receipt is None or receipt.binding != b:
        raise BindingError("binding missing or conflicting")
    return receipt


async def bind(session: AsyncSession, b: Binding, *, owner_id: str, server_id: str,
               run_token: str, never_entered_ok: bool = False) -> Receipt:
    """`never_entered_ok` (только production-actuator): прежний ЗАВЕРШЁННЫЙ запуск без квитанции не входил в runtime —
    `begin_execution` коммитится до входа, значит без неё входа не было — и повторному запуску не мешает.
    Запуск с квитанцией, не подтверждённой как `quiescent`, блокирует всегда."""
    control, task, run = await _locked(session, b, owner_id=owner_id, server_id=server_id)
    stored = _read(run)
    if stored is not None:
        return _matching(run, b)  # replay returns evidence only, never execution authority
    await _check_admitted_context(session, task, b, owner_id=owner_id)
    await _authorize_run_locked(session, control, task, run.run_id, run_token, allow_starting=True)
    prior = (await session.scalars(select(AgentRun).where(AgentRun.task_id == task.id,
                                                        AgentRun.run_id != run.run_id)
                                  .order_by(AgentRun.run_id).with_for_update())).all()
    for old in prior:
        receipt = _read(old)
        if receipt is None and never_entered_ok and old.status in _ENDED_RUN and old.finished_at is not None:
            continue
        # Even an unclaimed old binding might represent a disconnected runtime.
        if receipt is None or receipt.state != "quiescent":
            raise BindingError("prior execution requires reconciliation")
    receipt = Receipt(binding=b)
    _write(run, receipt)
    await session.flush()
    return receipt


async def begin_execution(session: AsyncSession, b: Binding, *, owner_id: str, server_id: str,
                          run_token: str) -> tuple[Receipt, bool]:
    control, task, run = await _locked(session, b, owner_id=owner_id, server_id=server_id)
    receipt = _matching(run, b)
    if receipt.receipt_id is not None:
        return receipt, False
    await _check_admitted_context(session, task, b, owner_id=owner_id)
    await _authorize_run_locked(session, control, task, run.run_id, run_token, allow_starting=True)
    receipt = Receipt(binding=b, receipt_id=str(uuid4()), state="execution_unknown")
    _write(run, receipt)
    await session.flush()
    return receipt, True  # MUST commit before calling any runtime


async def recover(session: AsyncSession, b: Binding, *, owner_id: str, server_id: str) -> Receipt:
    _, _, run = await _locked(session, b, owner_id=owner_id, server_id=server_id)
    return _matching(run, b)  # no claim, lease renewal, complete or automatic retry


async def acknowledge_quiescence(session: AsyncSession, b: Binding, *, owner_id: str,
                                 server_id: str, receipt_id: str, observation_id: str,
                                 exited: bool, inventory: set[str] | None) -> Receipt:
    """Trusted actuator observation, not owner-supplied HTTP data or logical cancel.

    Exact old run may acknowledge after revoke/expiry, but cannot affect new run.
    None inventory means unknown; only observed physical exit + empty set is proof.
    """
    _, _, run = await _locked(session, b, owner_id=owner_id, server_id=server_id)
    receipt = _matching(run, b)
    _uuid(observation_id)
    if receipt.receipt_id is None or receipt.receipt_id != receipt_id:
        raise BindingError("unknown receipt")
    if exited is not True or type(inventory) is not set or inventory:
        raise BindingError("physical exit unconfirmed")
    if receipt.physical_ack_id is not None:
        if receipt.physical_ack_id != observation_id:
            raise BindingError("conflicting observation")
        return receipt
    receipt = Receipt(binding=b, receipt_id=receipt_id, state="quiescent",
                      physical_ack_id=observation_id)
    _write(run, receipt)
    await session.flush()
    return receipt
