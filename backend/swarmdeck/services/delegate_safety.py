"""L10-DELEGATE-SAFETY: жизненный цикл делегированных детей, capability-хэндл и наследование остановки.

Три отдельных факта, которые нельзя подменять друг другом:
- логическое состояние задачи (`tasks` — единственный авторитет очереди и состояния);
- физическое состояние запуска (`harness_control.physical_state`: квитанция quiescence, а не надежда);
- проекция в контракт статусов ребёнка: неизвестность не маскируется под успех или отмену.

Capability-хэндл — HMAC-SHA256 от канонических claims (root, parent, child, role, потолок прав), подписанный
серверным ключом (`SWARMDECK_HMAC_KEY_FILE`). Хэндл привязан к родителю И задаче: чужой, подделанный или
перенесённый на другого ребёнка хэндл отклоняется. Токен run в хэндл не входит и нигде не хранится.

Остановка владельца из сессии-прародителя доходит до всех живых потомков, даже если родитель уже мёртв
(терминален): каждый узел получает квитанцию `delegate_cancel_receipts` (повтор запроса идемпотентен).
Steer владельца аналогично раздаётся живым потомкам строками `task_overrides` — доставка/применение
фиксируются существующим механизмом `harness_control` (delivered/applied), а не фактом записи.

Fence инструментов: права ребёнка — матрица роли ∩ потолок родителя минус недоступное на сервере;
малая роль (researcher/finder/browser) не получает write/bash ни при каком потолке родителя.
Границы ролей и переноса прав — `dontdo.guards.spawn` (→ п. B43), матрица — `capabilities`.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.crypto import KEY_BYTES, constant_time_equal
from swarmdeck.core.models.core import AgentRun, Task
from swarmdeck.core.models.delegate_safety import DelegateCancelReceipt
from swarmdeck.core.models.harness_children import HarnessChild
from swarmdeck.services import capabilities, harness_control, steering, tasks
from swarmdeck.services.common import database_errors
from swarmdeck.wire.enums import TERMINAL_TASK_STATES
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import int_to_rev

_HANDLE_DOMAIN = b"swarmdeck-delegate-handle-v1\x00"
_HANDLE_PREFIX = "dh1."
_SMALL_ROLES = frozenset({"researcher", "finder", "browser"})
_WRITE_BASH = frozenset({"files.write", "shell.exec", "sandbox.exec", "patch.propose"})
_KNOWN_TASK_STATES = frozenset({"queued", "starting", "running", "waiting", "paused", "done", "failed", "cancelled"})


class ChildStatus(StrEnum):
    """Контракт статусов ребёнка (L10). UNKNOWN — честная неизвестность, не замаскированная под терминал."""

    PENDING = "PENDING"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    INTERRUPTED = "INTERRUPTED"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    CANCELLED = "CANCELLED"
    UNKNOWN = "UNKNOWN"


# --- проекция статусов ----------------------------------------------------------------------------------

def project_status(task_state: str, result_outcome: str | None, runs: Sequence[AgentRun]) -> ChildStatus:
    """Логическое состояние + физическое состояние запусков → контракт. Неизвестность не маскируется:
    неподтверждённая квитанция (physical unknown) даёт UNKNOWN при любом логическом состоянии;
    отмена без подтверждения остановки runtime — CANCEL_REQUESTED, а не CANCELLED."""
    if task_state not in _KNOWN_TASK_STATES:
        return ChildStatus.UNKNOWN
    physical = harness_control.physical_state(list(runs))["state"]
    if physical == "unknown":
        return ChildStatus.UNKNOWN
    settled = physical in harness_control.SETTLED_PHYSICAL
    if task_state == "cancelled":
        return ChildStatus.CANCELLED if settled else ChildStatus.CANCEL_REQUESTED
    if task_state in ("done", "failed"):
        if not settled:
            return ChildStatus.UNKNOWN  # задача терминальна, но runtime может ещё исполняться — не выдаём итог
        if task_state == "failed":
            return ChildStatus.FAILED
        # Quiescence only proves the runtime stopped. Success must belong to the latest attempt.
        latest = max(runs, key=lambda run: run.attempt_no, default=None)
        if latest is not None and latest.status == "finished" and result_outcome in ("completed", "partial"):
            return ChildStatus.SUCCEEDED
        return ChildStatus.UNKNOWN
    if physical == "stopping":
        return ChildStatus.CANCEL_REQUESTED  # отзыв запрошен, подтверждение ещё не получено
    if task_state == "queued":
        return ChildStatus.PENDING
    if task_state == "starting":
        return ChildStatus.STARTING
    if task_state == "paused":
        return ChildStatus.INTERRUPTED
    if task_state in ("running", "waiting"):
        if physical == "none":
            return ChildStatus.UNKNOWN  # running без единого запуска — противоречие, не маскируем
        if settled:
            return ChildStatus.INTERRUPTED  # запуск завершён, задача жива (ожидает повтор/диспетчер)
        return ChildStatus.RUNNING
    return ChildStatus.UNKNOWN


@dataclass(frozen=True)
class StatusView:
    task_id: uuid.UUID
    parent_task_id: uuid.UUID | None
    root_task_id: uuid.UUID
    role: str
    status: ChildStatus
    logical_state: str
    physical: dict[str, Any]
    outcome: str | None
    revision: str


async def _runs_of(session: AsyncSession, task_ids: Collection[uuid.UUID]) -> dict[uuid.UUID, list[AgentRun]]:
    out: dict[uuid.UUID, list[AgentRun]] = {tid: [] for tid in task_ids}
    if not out:
        return out
    for run in (await session.scalars(select(AgentRun).where(AgentRun.task_id.in_(list(task_ids)))
                                      .order_by(AgentRun.attempt_no).execution_options(populate_existing=True))).all():
        out[run.task_id].append(run)
    return out


def _view(task: Task, runs: Sequence[AgentRun]) -> StatusView:
    physical = harness_control.physical_state(list(runs))
    status = project_status(task.state, task.result_outcome, runs)
    # The logical state is diagnostic; only a confirmed terminal status publishes an outcome.
    outcome = task.result_outcome if status in (ChildStatus.SUCCEEDED, ChildStatus.FAILED, ChildStatus.CANCELLED) else None
    return StatusView(task.id, task.parent_id, task.root_id, task.role,
                      status, task.state, physical, outcome, int_to_rev(task.revision))


@database_errors
async def status(session: AsyncSession, *, owner_id: uuid.UUID, task_id: uuid.UUID) -> StatusView:
    """Статус одного ребёнка владельцу (owner-scoped, без токена run)."""
    task = await tasks.require_owner(session, task_id, owner_id)
    runs = (await _runs_of(session, [task.id]))[task.id]
    return _view(task, runs)


@database_errors
async def tree_statuses(session: AsyncSession, *, owner_id: uuid.UUID, root_task_id: uuid.UUID) -> tuple[StatusView, ...]:
    """Статусы всего дерева владельца, включая детей мёртвого родителя."""
    root = await tasks.require_owner(session, root_task_id, owner_id)
    ids = await tasks._subtree_ids(session, root.id)
    nodes = list((await session.scalars(select(Task).where(Task.id.in_(ids))
                                        .order_by(Task.depth, Task.created_at, Task.id)
                                        .execution_options(populate_existing=True))).all())
    runs = await _runs_of(session, [t.id for t in nodes])
    return tuple(_view(t, runs[t.id]) for t in nodes)


# --- HMAC capability-хэндл ------------------------------------------------------------------------------

@dataclass(frozen=True)
class HandleClaims:
    root_task_id: uuid.UUID
    parent_task_id: uuid.UUID
    child_task_id: uuid.UUID
    role: str
    capabilities: tuple[str, ...]


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _check_key(key: bytes) -> None:
    if not isinstance(key, bytes) or len(key) != KEY_BYTES:
        raise SwarmError(ErrorCode.authority_unavailable)


def issue_handle(key: bytes, *, root_task_id: uuid.UUID, parent_task_id: uuid.UUID, child_task_id: uuid.UUID,
                 role: str, capabilities: Collection[str]) -> str:
    """Подписанный хэндл, привязанный к (root, parent, child, role, потолок прав). Ключ — серверный HMAC-ключ."""
    _check_key(key)
    claims = {"v": 1, "root": str(root_task_id), "parent": str(parent_task_id), "child": str(child_task_id),
              "role": role, "caps": sorted(set(capabilities))}
    body = _b64(json.dumps(claims, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(key, _HANDLE_DOMAIN + body.encode("ascii"), hashlib.sha256).digest()
    return _HANDLE_PREFIX + body + "." + _b64(sig)


def _parse_handle(key: bytes, handle: str) -> HandleClaims:
    """Любой дефект (формат, подпись, claims) — forbidden, без подробностей наружу."""
    _check_key(key)
    try:
        if not isinstance(handle, str) or not handle.startswith(_HANDLE_PREFIX):
            raise ValueError
        body, sig = handle[len(_HANDLE_PREFIX):].split(".")
        want = hmac.new(key, _HANDLE_DOMAIN + body.encode("ascii"), hashlib.sha256).digest()
        # Compare the wire representation so padding and ignored characters cannot alias a handle.
        if not constant_time_equal(_b64(want).encode("ascii"), sig.encode("ascii")):
            raise ValueError
        raw = _unb64(body)
        if _b64(raw) != body:
            raise ValueError
        claims = json.loads(raw.decode("utf-8"))
        if claims.get("v") != 1:
            raise ValueError
        root, parent, child = uuid.UUID(claims["root"]), uuid.UUID(claims["parent"]), uuid.UUID(claims["child"])
        role, caps = claims["role"], claims["caps"]
        if not isinstance(role, str) or not role or not isinstance(caps, list) or not all(isinstance(c, str) for c in caps):
            raise ValueError
        if caps != sorted(set(caps)):
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError, UnicodeError):
        raise SwarmError(ErrorCode.forbidden) from None
    return HandleClaims(root, parent, child, role, tuple(caps))


def verify_handle(key: bytes, handle: str, *, parent_task_id: uuid.UUID, child_task_id: uuid.UUID) -> HandleClaims:
    """Проверка подписи И привязки: хэндл другого родителя или другой задачи отклоняется."""
    claims = _parse_handle(key, handle)
    if claims.parent_task_id != parent_task_id or claims.child_task_id != child_task_id:
        raise SwarmError(ErrorCode.forbidden)
    return claims


def handle_key() -> bytes:
    """Серверный HMAC-ключ из файла с правами 600 (канон B1/B2): значение не логируется и не возвращается в DTO."""
    from swarmdeck.core.crypto import CryptoConfigurationError, load_key_reference

    try:
        return load_key_reference("SWARMDECK_HMAC_KEY_FILE")
    except CryptoConfigurationError:
        raise SwarmError(ErrorCode.authority_unavailable) from None


@database_errors
async def issue_child_handle(session: AsyncSession, key: bytes, *, task_id: uuid.UUID, run_id: uuid.UUID,
                             run_token: str, child_task_id: uuid.UUID) -> str:
    """Хэндл на ребёнка действующему запуску родителя: допуск тот же, что у collect/wait (токен, аренда, эпохи),
    плюс квитанция порождения — чужой или не порождённый этим родителем ребёнок хэндл не получает."""
    from swarmdeck.services.leases import _authorize_run_locked

    control = await tasks._lock_control(session)
    root, rows = await tasks._lock_task_tree(session, task_id, [child_task_id])
    parent = rows[task_id]
    await _authorize_run_locked(session, control, parent, run_id, run_token, allow_starting=False)
    receipt = await session.scalar(select(HarnessChild).where(
        HarnessChild.parent_task_id == task_id, HarnessChild.child_task_id == child_task_id))
    if receipt is None:
        raise SwarmError(ErrorCode.forbidden)
    child = rows[child_task_id]
    ceiling = (child.params or {}).get("capability_ceiling")
    caps = tool_fence(child.role, ceiling if isinstance(ceiling, list) else ())
    return issue_handle(key, root_task_id=root.id, parent_task_id=task_id, child_task_id=child_task_id,
                        role=child.role, capabilities=caps)


@database_errors
async def collect_with_handle(session: AsyncSession, key: bytes, *, handle: str, parent_task_id: uuid.UUID,
                              child_task_id: uuid.UUID) -> StatusView:
    """Чтение статуса ребёнка по capability-хэндлу (без токена run): подпись + привязка + фактическая связь в БД."""
    claims = verify_handle(key, handle, parent_task_id=parent_task_id, child_task_id=child_task_id)
    task = await session.get(Task, child_task_id, populate_existing=True)
    if task is None or task.parent_id != parent_task_id or task.root_id != claims.root_task_id:
        raise SwarmError(ErrorCode.forbidden)
    runs = (await _runs_of(session, [task.id]))[task.id]
    return _view(task, runs)


# --- fence инструментов ребёнка -------------------------------------------------------------------------

def tool_fence(role: str, parent_capabilities: Collection[str] | None) -> frozenset[str]:
    """Эффективные права ребёнка: матрица роли ∩ потолок родителя минус недоступное на сервере.
    Малая роль не получает write/bash даже если потолок родителя их содержит (двойной пояс поверх матрицы).
    Порождение ребёнку не передаётся никогда (как в `tasks.spawn_child` и `harness.children.child_rights`)."""
    from swarmdeck.services import harness_runtime

    resolved = capabilities.resolve_role(role)
    granted = set(capabilities.grant_for(resolved, parent_capabilities=parent_capabilities))
    granted -= harness_runtime.WITHHELD
    granted.discard("children.spawn")
    if resolved in _SMALL_ROLES:
        granted -= _WRITE_BASH
    return frozenset(granted)


# --- остановка и steer из сессии-прародителя --------------------------------------------------------------

@dataclass(frozen=True)
class CancelReceiptView:
    request_id: uuid.UUID
    task_id: uuid.UUID
    parent_task_id: uuid.UUID | None
    from_state: str
    final_state: str
    revoked_run_id: uuid.UUID | None
    already_terminal: bool


@dataclass(frozen=True)
class StopResult:
    request_id: uuid.UUID
    root_task_id: uuid.UUID
    receipts: tuple[CancelReceiptView, ...]
    cancelled_now: int


def _receipt_view(row: DelegateCancelReceipt) -> CancelReceiptView:
    return CancelReceiptView(row.request_id, row.task_id, row.parent_task_id, row.from_state, row.final_state,
                             row.revoked_run_id, row.already_terminal)


@database_errors
async def stop_subtree(session: AsyncSession, *, owner_id: uuid.UUID, root_task_id: uuid.UUID,
                       reason: str = "Остановлено владельцем.", request_id: uuid.UUID | None = None,
                       expected_revision: str | None = None, correlation_id: str | None = None) -> StopResult:
    """СТОП дерева из сессии-прародителя: все живые потомки отменяются, каждый узел получает квитанцию.

    Работает и когда родитель (корень) уже терминален: живые дети мёртвого родителя всё равно останавливаются.
    Повтор `request_id` для того же поддерева идемпотентен: те же квитанции, без новых отмен. Отмена — через канонический
    `tasks.cancel_task` (отзыв запусков, события, ожидания); квитанция лишь подтверждает факт, не подменяет его."""
    seed = await tasks.require_owner(session, root_task_id, owner_id)
    request = request_id or uuid.uuid4()
    await tasks._lock_control(session)
    root = await tasks._lock_root(session, seed.root_id)
    stored = await cancel_receipts(session, owner_id=owner_id, root_task_id=seed.id, request_id=request)
    if stored:
        return StopResult(request, seed.id, stored, 0)
    ids = await tasks._subtree_ids(session, seed.id)
    locked = await tasks._lock_task_rows(session, root, ids)
    # The lock helper also returns the global root, which can be outside the selected subtree.
    rows = {tid: locked[tid] for tid in ids}
    if expected_revision is not None:
        tasks._check_revision(rows[seed.id], expected_revision)
    before = {tid: (rows[tid].state, rows[tid].active_run_id, rows[tid].revision) for tid in ids}
    live = {tid for tid in ids if before[tid][0] not in TERMINAL_TASK_STATES}
    # верхние живые узлы: их предки уже терминальны — cancel_task(subtree=True) накроет всё под ними
    tops = sorted(tid for tid in live if all(a not in live for a in _ancestors(rows, tid)))
    for tid in tops:
        await tasks.cancel_task(session, tid, expected_revision=int_to_rev(before[tid][2]), subtree=True,
                                reason=reason, correlation_id=correlation_id)
    await session.flush()
    fresh = await tasks._lock_task_rows(session, root, ids)
    values = []
    for tid in sorted(ids):
        state0, run0, _ = before[tid]
        node = fresh[tid]
        values.append(dict(request_id=request, task_id=tid, root_task_id=seed.id, parent_task_id=node.parent_id,
                           owner_id=owner_id, reason=reason, from_state=state0, final_state=node.state,
                            revoked_run_id=run0, already_terminal=state0 in TERMINAL_TASK_STATES))
    await session.execute(pg_insert(DelegateCancelReceipt).values(values))
    stored = await cancel_receipts(session, owner_id=owner_id, root_task_id=seed.id, request_id=request)
    cancelled_now = sum(1 for r in stored if not r.already_terminal and r.final_state == "cancelled")
    return StopResult(request, seed.id, stored, cancelled_now)


def _ancestors(rows: dict[uuid.UUID, Task], task_id: uuid.UUID) -> list[uuid.UUID]:
    out: list[uuid.UUID] = []
    parent = rows[task_id].parent_id
    while parent is not None and parent in rows:
        out.append(parent)
        parent = rows[parent].parent_id
    return out


@database_errors
async def cancel_receipts(session: AsyncSession, *, owner_id: uuid.UUID, root_task_id: uuid.UUID,
                          request_id: uuid.UUID | None = None) -> tuple[CancelReceiptView, ...]:
    """Квитанции остановки дерева владельцу: подтверждение отмены читается, а не предполагается."""
    root = await tasks.require_owner(session, root_task_id, owner_id)
    stmt = select(DelegateCancelReceipt).where(DelegateCancelReceipt.root_task_id == root.id,
                                               DelegateCancelReceipt.owner_id == owner_id)
    if request_id is not None:
        stmt = stmt.where(DelegateCancelReceipt.request_id == request_id)
    rows = (await session.scalars(stmt.order_by(DelegateCancelReceipt.created_at, DelegateCancelReceipt.task_id)
                                  .execution_options(populate_existing=True))).all()
    return tuple(_receipt_view(r) for r in rows)


@dataclass(frozen=True)
class SteerDelivery:
    task_id: uuid.UUID
    override_id: uuid.UUID | None  # None: узел терминален, указание ему не доставляется
    state: str


@database_errors
async def steer_subtree(session: AsyncSession, *, owner_id: uuid.UUID, root_task_id: uuid.UUID,
                        kind: str, text: str, override_id: uuid.UUID | None = None) -> tuple[SteerDelivery, ...]:
    """Указание владельца из сессии-прародителя — всем живым узлам дерева (мёртвый родитель не блокирует детей).
    Запись строки — не применение: доставка/применение фиксируются `harness_control` (delivered/applied)."""
    seed = await tasks.require_owner(session, root_task_id, owner_id)
    await tasks._lock_control(session)
    root = await tasks._lock_root(session, seed.root_id)
    ids = await tasks._subtree_ids(session, seed.id)
    rows = await tasks._lock_task_rows(session, root, ids)
    out: list[SteerDelivery] = []
    terminal = {s.value for s in TERMINAL_TASK_STATES}
    for tid in sorted(ids, key=lambda t: (rows[t].depth, t)):
        node = rows[tid]
        if node.state in terminal:
            out.append(SteerDelivery(tid, None, node.state))
            continue
        node_override = override_id if tid == seed.id or override_id is None else uuid.uuid5(override_id, str(tid))
        added = await steering.add(session, tid, kind, text, override_id=node_override)
        out.append(SteerDelivery(tid, uuid.UUID(added["override_id"]), node.state))
    return tuple(out)
