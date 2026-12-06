"""Долговечные дети harness (B2): порождение, ожидание, сбор итогов и общее дерево.

Единственный серверный путь порождения — `tasks.spawn_child` (C01): здесь только ключ идемпотентности
(root, parent, spawn_key), квитанция `harness_children` в ТОЙ ЖЕ транзакции, что и задача-ребёнок, и квитанции доставки
итога. Повтор после падения (до/после INSERT ребёнка, до/после чекпоинта родителя) возвращает ту же задачу, а не новую.
Авторитет очереди и состояния — `tasks`; здесь он не дублируется. Токен run нигде не хранится. Ошибки — коды `SwarmError`.
"""

from __future__ import annotations

import os
import re
import shutil
import uuid
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from harness.server_children import PartResult, materialize_merge, merge_results
from harness.server_runtime import ResultSet, ServerRuntimeError, tree_manifest
from harness.workspace_manifest import ManifestEntry, parse_canonical_bytes
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.core import AgentRun, Task
from swarmdeck.core.models.harness_children import HarnessChild, HarnessChildDelivery
from swarmdeck.core.models.harness_results import HarnessResult
from swarmdeck.core.models.usage import UsageEventRow, UsageSettlement
from swarmdeck.services import delegate_safety, harness_context, harness_results, tasks
from swarmdeck.services.common import database_errors
from swarmdeck.services.harness_runtime import SERVER_ROLES
from swarmdeck.wire.enums import TERMINAL_TASK_STATES
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import int_to_rev

KEY = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_TERMINAL = {state.value for state in TERMINAL_TASK_STATES}
SPAWN_NAMESPACE = uuid.UUID("0b2c5c1e-5b3a-5d9e-8a57-6c4f0d2b7e11")


@dataclass(frozen=True)
class Spawned:
    child_task_id: uuid.UUID
    key: str
    role: str
    goal: str
    existing: bool


@dataclass(frozen=True)
class ChildView:
    child_task_id: uuid.UUID
    key: str
    role: str
    state: str
    terminal: bool
    outcome: str | None      # completed | partial | failed | cancelled
    summary: str
    limitations: tuple[str, ...]
    run_id: uuid.UUID | None  # запуск, закончивший задачу (последняя попытка)
    attempt_no: int | None
    result_id: uuid.UUID | None  # строка harness_results именно этого запуска
    status: delegate_safety.ChildStatus
    tokens_in: int = 0
    tokens_out: int = 0
    unknown_usage: bool = False
    usd: float | None = None
    elapsed_s: float = 0.0
    model_profile: str | None = None


@dataclass(frozen=True)
class WaitView:
    suspended: bool          # True: родитель переведён в ожидание, ЭТОТ запуск отозван — runtime обязан остановиться
    children: tuple[ChildView, ...]


def request_id(parent_task_id: uuid.UUID, key: str) -> uuid.UUID:
    return uuid.uuid5(SPAWN_NAMESPACE, f"{parent_task_id}:{key}")


def _key(value: str) -> str:
    if not isinstance(value, str) or not KEY.fullmatch(value) or value == "root":  # "root" — метка собственного результата в слиянии
        raise SwarmError(ErrorCode.validation_error)
    return value


async def _receipt(session: AsyncSession, root_id: uuid.UUID, parent_id: uuid.UUID, key: str) -> HarnessChild | None:
    return await session.scalar(select(HarnessChild).where(
        HarnessChild.root_task_id == root_id, HarnessChild.parent_task_id == parent_id, HarnessChild.spawn_key == key
    ).execution_options(populate_existing=True))


@database_errors
async def spawn(session: AsyncSession, *, task_id: uuid.UUID, run_id: uuid.UUID, run_token: str, key: str,
                role: str, goal: str) -> Spawned:
    """Идемпотентно по (root, parent, key): повтор — та же задача, прежняя цель главнее новой."""
    key = _key(key)
    if role not in SERVER_ROLES:
        raise SwarmError(ErrorCode.validation_error)
    control = await tasks._lock_control(session)  # порядок замков тот же, что у spawn_child/wait_for_children: control → дерево
    root, rows = await tasks._lock_task_tree(session, task_id)  # общий замок дерева: повторы одного ключа выстраиваются в очередь
    parent = rows[task_id]
    if not harness_context.is_harness(parent.params):
        raise SwarmError(ErrorCode.unsupported_feature)
    await _authorize(session, control, parent, run_id, run_token)  # и для уже известной квитанции: отозванный запуск ничего не читает
    from swarmdeck.services.harness_runtime import InvalidLaunch, require_supported_tree_budget

    try:
        require_supported_tree_budget(root, parent)
    except InvalidLaunch as exc:
        raise SwarmError(ErrorCode.unsupported_feature, str(exc)) from None
    known = await _receipt(session, root.id, parent.id, key)
    if known is not None:
        return Spawned(known.child_task_id, key, known.role, known.goal, True)
    result = await tasks.spawn_child(
        session, parent.id, run_id=run_id, run_token=run_token, expected_revision=int_to_rev(parent.revision),
        child_request_id=request_id(parent.id, key), role=role, goal=goal)
    child_id = uuid.UUID(result.child_task.task_id)
    attempt = await session.scalar(select(AgentRun.attempt_no).where(AgentRun.run_id == run_id))
    child = await session.get(Task, child_id, populate_existing=True)
    await session.execute(pg_insert(HarnessChild).values(
        child_task_id=child_id, owner_id=parent.created_by, root_task_id=root.id, parent_task_id=parent.id,
        spawn_key=key, parent_run_id=run_id, parent_attempt_no=attempt, child_request_id=request_id(parent.id, key),
        role=child.role, goal=child.goal).on_conflict_do_nothing())
    row = await _receipt(session, root.id, parent.id, key)
    if row is None or row.child_task_id != child_id:
        raise SwarmError(ErrorCode.state_conflict)
    return Spawned(child_id, key, row.role, row.goal, False)


async def _views(session: AsyncSession, parent_id: uuid.UUID, child_ids: list[uuid.UUID]) -> tuple[ChildView, ...]:
    if not child_ids or len(set(child_ids)) != len(child_ids):
        raise SwarmError(ErrorCode.validation_error)
    receipts = {r.child_task_id: r for r in (await session.scalars(select(HarnessChild).where(
        HarnessChild.parent_task_id == parent_id, HarnessChild.child_task_id.in_(child_ids))
        .execution_options(populate_existing=True))).all()}
    if set(receipts) != set(child_ids):
        raise SwarmError(ErrorCode.forbidden)  # чужой или не порождённый этим родителем
    out = []
    runs = await delegate_safety._runs_of(session, child_ids)
    for cid in child_ids:
        task = await session.get(Task, cid, populate_existing=True)
        run = runs[cid][-1] if runs[cid] else None
        status = delegate_safety.project_status(task.state, task.result_outcome, runs[cid])
        terminal = status in {delegate_safety.ChildStatus.SUCCEEDED, delegate_safety.ChildStatus.FAILED,
                              delegate_safety.ChildStatus.CANCELLED}
        outcome = None
        summary = ""
        limits = ()
        result_id = None
        tokens_in = 0
        tokens_out = 0
        unknown_usage = False
        usd: float | None = None
        elapsed_s = 0.0
        model_profile: str | None = None
        if terminal:
            outcome = "cancelled" if task.state == "cancelled" else (task.result_outcome or "failed")
            result = task.result if isinstance(task.result, dict) else {}
            summary = str(result.get("summary") or result.get("reason") or "")
            limits = tuple(str(x) for x in result.get("limitations") or ())
            if run is not None:
                res = await session.scalar(select(HarnessResult).where(HarnessResult.run_id == run.run_id))
                if res is not None:
                    result_id = res.result_id
                    tokens_in = int(res.tokens_in or 0)
                    tokens_out = int(res.tokens_out or 0)
                    unknown_usage = bool(res.unknown_usage)
                    usd = res.usd
                    elapsed_s = float(res.elapsed_s or 0.0)
                    model_profile = res.model_profile
                else:
                    usage_row = await session.execute(
                        select(
                            func.coalesce(func.sum(UsageEventRow.tokens_in), 0),
                            func.coalesce(func.sum(UsageEventRow.tokens_out), 0),
                            func.max(UsageEventRow.model),
                        ).where(UsageEventRow.run_id == run.run_id, UsageEventRow.entry_kind == "attempt_final")
                    )
                    tin, tout, mod = usage_row.one()
                    tokens_in = int(tin or 0)
                    tokens_out = int(tout or 0)
                    model_profile = mod
                    settled = await session.scalar(
                        select(func.sum(UsageSettlement.effective_cost_usd))
                        .join(UsageEventRow, UsageSettlement.attempt_id == UsageEventRow.attempt_id)
                        .where(UsageEventRow.run_id == run.run_id, UsageEventRow.entry_kind == "attempt_final")
                    )
                    usd = float(settled) if settled is not None else None
                    if tokens_in == 0 and tokens_out == 0 and usd is None:
                        unknown_usage = True
        out.append(ChildView(cid, receipts[cid].spawn_key, task.role, task.state, terminal, outcome, summary, limits,
                              None if run is None else run.run_id, None if run is None else run.attempt_no, result_id, status,
                              tokens_in=tokens_in, tokens_out=tokens_out, unknown_usage=unknown_usage,
                              usd=usd, elapsed_s=elapsed_s, model_profile=model_profile))
    return tuple(out)


async def _deliver(session: AsyncSession, parent_id: uuid.UUID, parent_run: uuid.UUID, views: tuple[ChildView, ...]) -> None:
    for v in views:
        if v.terminal and v.run_id is not None and v.attempt_no is not None and v.outcome is not None:
            await session.execute(pg_insert(HarnessChildDelivery).values(
                child_task_id=v.child_task_id, child_run_id=v.run_id, parent_task_id=parent_id, parent_run_id=parent_run,
                attempt_no=v.attempt_no, outcome=v.outcome).on_conflict_do_nothing())


async def _authorize(session: AsyncSession, control: Any, parent: Task, run_id: uuid.UUID, run_token: str) -> None:
    """Тот же допуск запуска, что у spawn_child (токен, активная аренда, эпохи, не на паузе); замки уже взяты: control → дерево."""
    from swarmdeck.services.leases import _authorize_run_locked

    await _authorize_run_locked(session, control, parent, run_id, run_token, allow_starting=False)


def _verify_handles(task_id: uuid.UUID, child_ids: list[uuid.UUID], handles: dict[uuid.UUID, str]) -> None:
    if set(handles) != set(child_ids):
        raise SwarmError(ErrorCode.forbidden)
    key = delegate_safety.handle_key()
    for cid in child_ids:
        delegate_safety.verify_handle(key, handles[cid], parent_task_id=task_id, child_task_id=cid)


@database_errors
async def collect(session: AsyncSession, *, task_id: uuid.UUID, run_id: uuid.UUID, run_token: str,
                  child_ids: list[uuid.UUID], handles: dict[uuid.UUID, str] | None = None) -> tuple[ChildView, ...]:
    """Текущее состояние детей без изменения задач; терминальные итоги фиксируются как доставленные этому запуску родителя.

    Запуск родителя обязан быть действующим (токен, аренда): отозванный запуск не забирает квитанцию доставки."""
    control = await tasks._lock_control(session)
    _, rows = await tasks._lock_task_tree(session, task_id)
    await _authorize(session, control, rows[task_id], run_id, run_token)
    if handles is not None:
        _verify_handles(task_id, child_ids, handles)
    views = await _views(session, task_id, list(child_ids))
    await _deliver(session, task_id, run_id, views)
    return views


@database_errors
async def wait(session: AsyncSession, *, task_id: uuid.UUID, run_id: uuid.UUID, run_token: str,
               child_ids: list[uuid.UUID], handles: dict[uuid.UUID, str] | None = None) -> WaitView:
    """Все дети терминальны — итоги сразу (родитель не трогается). Иначе общий wait_for_children: родитель ждёт, запуск отозван."""
    children = list(child_ids)
    control = await tasks._lock_control(session)
    _, rows = await tasks._lock_task_tree(session, task_id, children)
    parent = rows[task_id]
    await _authorize(session, control, parent, run_id, run_token)
    if handles is not None:
        _verify_handles(task_id, children, handles)
    views = await _views(session, task_id, children)
    if all(v.terminal for v in views):
        await _deliver(session, task_id, run_id, views)
        return WaitView(False, views)
    if all(v.state in _TERMINAL for v in views):
        # Очередь ждёт логический терминал, а не физическую квитанцию; не отзывать родителя бесполезным wait.
        return WaitView(False, views)
    await tasks.wait_for_children(
        session, task_id, run_id=run_id, run_token=run_token, expected_revision=int_to_rev(parent.revision),
        child_task_ids=children, checkpoint_artifact_id=uuid.uuid5(SPAWN_NAMESPACE, f"wait:{run_id}:{sorted(map(str, children))}"))
    return WaitView(True, views)


@database_errors
async def cancel_child(session: AsyncSession, *, task_id: uuid.UUID, run_id: uuid.UUID, run_token: str,
                       child_id: uuid.UUID, reason: str = "Отменено родителем.") -> bool:
    """Отменить дочернюю задачу (с поддеревом) от имени действующего запуска родителя."""
    control = await tasks._lock_control(session)
    _, rows = await tasks._lock_task_tree(session, task_id, [child_id])
    parent = rows[task_id]
    await _authorize(session, control, parent, run_id, run_token)
    receipt = await session.scalar(select(HarnessChild).where(
        HarnessChild.parent_task_id == task_id, HarnessChild.child_task_id == child_id,
    ))
    if receipt is None:
        raise SwarmError(ErrorCode.forbidden)
    child = rows[child_id]
    if child.state in _TERMINAL:
        return False
    stop = await delegate_safety.stop_subtree(
        session, owner_id=parent.created_by, root_task_id=child_id,
        reason=reason, request_id=uuid.uuid5(SPAWN_NAMESPACE, f"cancel:{run_id}:{child_id}"),
        expected_revision=int_to_rev(child.revision),
    )
    return stop.cancelled_now > 0


# --- общее дерево -------------------------------------------------------------------------------------

@dataclass(frozen=True)
class TreeNode:
    task_id: uuid.UUID
    parent_task_id: uuid.UUID | None
    depth: int
    role: str
    state: str
    outcome: str | None
    steps: int | None
    model_calls: int | None
    cost_usd: Decimal
    result_digest: str | None
    files_count: int | None


@dataclass(frozen=True)
class Tree:
    root_task_id: uuid.UUID
    nodes: tuple[TreeNode, ...]
    total_cost_usd: Decimal


async def tree(session: AsyncSession, *, owner_id: uuid.UUID, root_task_id: uuid.UUID) -> Tree:
    """Общий read API: узлы дерева владельца с шагами, результатом и стоимостью. Стоимость берётся по финальной записи
    каждой попытки (`attempt_final`), поэтому повторные ревизии учёта не считаются дважды; итог — сумма узлов."""
    nodes = (await session.scalars(select(Task).where(Task.root_id == root_task_id, Task.created_by == owner_id)
                                   .order_by(Task.depth, Task.created_at, Task.id).execution_options(populate_existing=True))).all()
    if not nodes:
        raise SwarmError(ErrorCode.not_found)
    ids = [t.id for t in nodes]
    cost_rows = (await session.execute(
        select(UsageEventRow.task_id, func.coalesce(func.sum(UsageSettlement.effective_cost_usd), 0))
        .join(UsageSettlement, UsageSettlement.attempt_id == UsageEventRow.attempt_id)
        .where(UsageEventRow.entry_kind == "attempt_final", UsageEventRow.task_id.in_(ids)).group_by(UsageEventRow.task_id))).all()
    costs = {tid: Decimal(c) for tid, c in cost_rows}
    results: dict[uuid.UUID, HarnessResult] = {}
    for r in (await session.scalars(select(HarnessResult).where(HarnessResult.task_id.in_(ids)).order_by(HarnessResult.created_at))).all():
        results[r.task_id] = r
    out = []
    for t in nodes:
        r = results.get(t.id)
        ev: dict[str, Any] = r.evidence if r is not None else {}
        out.append(TreeNode(t.id, t.parent_id, t.depth, t.role, t.state, t.result_outcome,
                            ev.get("steps"), ev.get("model_calls"), costs.get(t.id, Decimal(0)),
                            None if r is None else r.result_digest, None if r is None else r.files_count))
    return Tree(root_task_id, tuple(out), sum((n.cost_usd for n in out), Decimal(0)))


# --- слияние результатов детей в результат родителя -----------------------------------------------------

@dataclass(frozen=True)
class ChildPart:
    key: str
    run_id: uuid.UUID
    owner_id: uuid.UUID
    node_id: uuid.UUID
    files: tuple[ManifestEntry, ...]
    deleted: tuple[str, ...]


@dataclass(frozen=True)
class Merged:
    files: tuple[ManifestEntry, ...]
    deleted: tuple[str, ...]
    evidence: dict[str, Any]
    conflicts: int


async def result_parts(session: AsyncSession, parent_task_id: uuid.UUID) -> tuple[ChildPart, ...]:
    """Артефакты последних успешных попыток детей; UNKNOWN не участвует в слиянии."""
    children = (await session.scalars(select(HarnessChild).where(HarnessChild.parent_task_id == parent_task_id)
                                      .order_by(HarnessChild.spawn_key))).all()
    runs_by_child = await delegate_safety._runs_of(session, [child.child_task_id for child in children])
    out = []
    for child in children:
        task = await session.get(Task, child.child_task_id, populate_existing=True)
        runs = runs_by_child[child.child_task_id]
        if task is None or delegate_safety.project_status(task.state, task.result_outcome, runs) != delegate_safety.ChildStatus.SUCCEEDED:
            continue
        run_id = runs[-1].run_id
        row = await session.scalar(select(HarnessResult).where(HarnessResult.run_id == run_id, HarnessResult.task_id == task.id))
        if row is not None:
            out.append(ChildPart(child.spawn_key, run_id, row.owner_id, row.node_id,
                                 parse_canonical_bytes(bytes(row.result_manifest)), tuple(row.deleted)))
    return tuple(out)


def merge_publish(store_root: Path, *, owner_id: uuid.UUID, node_id: uuid.UUID, run_id: uuid.UUID,
                  base: tuple[ManifestEntry, ...], own: ResultSet, own_dir: Path, parts: tuple[ChildPart, ...]) -> Merged:
    """Слить собственный результат родителя (`own`, опубликован в `own_dir`) и результаты детей в `files` запуска родителя.

    Неконфликтующие правки объединяются детерминированно; конфликты (одна и та же правка по-разному, удаление против
    правки) в файлы не попадают: версии сторон лежат рядом в `conflicts/<ключ>/<путь>`, а манифест слияния — в evidence."""
    store_root = Path(store_root)
    roots = {"root": Path(own_dir)} | {p.key: store_root / harness_results.remote_path(p.owner_id, p.node_id, p.run_id) for p in parts}
    merge = merge_results(base, [PartResult("root", own.files, own.deleted)]
                          + [PartResult(p.key, p.files, p.deleted) for p in parts])
    out_dir = store_root / harness_results.remote_path(owner_id, node_id, run_id)
    conflicts_dir = out_dir.parent / "conflicts"
    for target in (out_dir, conflicts_dir):  # уже опубликованное (повтор после сбоя) не трогаем и не затираем
        if os.path.lexists(target):
            raise ServerRuntimeError("destination_exists")
    materialize_merge(merge, roots, out_dir, conflicts_dir)  # сам убирает свой частичный результат при ошибке
    try:
        published = tree_manifest(out_dir)
    except BaseException:
        shutil.rmtree(out_dir, ignore_errors=True)  # каталоги созданы этим вызовом (существования выше не было)
        shutil.rmtree(conflicts_dir, ignore_errors=True)
        raise
    if tuple((e.path, e.sha256) for e in published) != tuple((e.path, e.sha256) for e in merge.entries):
        shutil.rmtree(out_dir, ignore_errors=True)
        shutil.rmtree(conflicts_dir, ignore_errors=True)
        raise ServerRuntimeError("changed_during_copy")
    evidence = {"merge": {
        "digest": merge.digest, "sources": ["root", *[p.key for p in parts]],
        "entries": [[e.path, e.source] for e in merge.entries], "deleted": list(merge.deleted),
        "conflicts": [{"path": c.path, "kind": c.kind, "sides": [[x.source, x.action, x.sha256] for x in c.sides]}
                      for c in merge.conflicts]}}
    return Merged(published, merge.deleted, evidence, len(merge.conflicts))


# --- мост синхронного runtime (поток harness) к async-сервисам -----------------------------------------

class ChildBridge:
    """Реализация `harness.server_children.ChildTransport` для потока runtime одного запуска родителя.

    Каждый вызов — своя короткая транзакция в цикле событий сервера; токен run живёт только в памяти этого объекта."""

    def __init__(self, sessionmaker, loop, *, task_id: uuid.UUID, run_id: uuid.UUID, run_token: str, timeout: float = 120.0) -> None:
        self._sm, self._loop, self._task, self._run, self._token, self._timeout = sessionmaker, loop, task_id, run_id, run_token, timeout

    def _call(self, coro):
        import asyncio

        from harness.port import ToolError

        try:
            return asyncio.run_coroutine_threadsafe(coro, self._loop).result(self._timeout)
        except SwarmError as exc:
            raise ToolError(f"сервер отказал: {exc.code.value}") from None

    @staticmethod
    def _outcome(v: ChildView):
        from harness.server_children import ChildOutcome

        return ChildOutcome(
            str(v.child_task_id), v.key, v.role, v.terminal, v.outcome, v.summary, v.limitations,
            None if v.result_id is None else str(v.result_id), v.attempt_no, v.status.value,
            tokens_in=v.tokens_in, tokens_out=v.tokens_out, unknown_usage=v.unknown_usage,
            usd=v.usd, elapsed_s=v.elapsed_s, model_profile=v.model_profile,
        )

    def spawn(self, key: str, role: str, goal: str):
        from harness.server_children import SpawnReceipt

        from swarmdeck.core.db import transaction

        async def go():
            async with transaction(self._sm) as session:
                child = await spawn(session, task_id=self._task, run_id=self._run, run_token=self._token, key=key, role=role, goal=goal)
                handle = await delegate_safety.issue_child_handle(session, delegate_safety.handle_key(), task_id=self._task,
                                                                  run_id=self._run, run_token=self._token,
                                                                  child_task_id=child.child_task_id)
                return child, handle

        s, handle = self._call(go())
        return SpawnReceipt(str(s.child_task_id), s.key, s.role, s.goal, s.existing, handle)

    async def _request_handles(self, session: AsyncSession, child_ids: list[uuid.UUID], handles) -> dict[uuid.UUID, str]:
        if handles is not None:
            return {uuid.UUID(cid): handle for cid, handle in handles.items()}
        if not child_ids:
            return {}
        # A restored checkpoint has only child IDs. Reissue under the current parent lease and spawn receipt.
        key = delegate_safety.handle_key()
        return {cid: await delegate_safety.issue_child_handle(
            session, key, task_id=self._task, run_id=self._run, run_token=self._token, child_task_id=cid,
        ) for cid in dict.fromkeys(child_ids)}

    def wait(self, child_ids, *, handles=None):
        from harness.server_children import WaitResult

        from swarmdeck.core.db import transaction

        async def go():
            async with transaction(self._sm) as session:
                ids = [uuid.UUID(c) for c in child_ids]
                return await wait(session, task_id=self._task, run_id=self._run, run_token=self._token,
                                  child_ids=ids, handles=await self._request_handles(session, ids, handles))

        view = self._call(go())
        return WaitResult(view.suspended, tuple(self._outcome(v) for v in view.children))

    def collect(self, child_ids, *, handles=None):
        from swarmdeck.core.db import transaction

        async def go():
            async with transaction(self._sm) as session:
                ids = [uuid.UUID(c) for c in child_ids]
                return await collect(session, task_id=self._task, run_id=self._run, run_token=self._token,
                                     child_ids=ids, handles=await self._request_handles(session, ids, handles))

        return tuple(self._outcome(v) for v in self._call(go()))

    def cancel(self, child_id: str) -> None:
        from swarmdeck.core.db import transaction

        async def go():
            async with transaction(self._sm) as session:
                await cancel_child(session, task_id=self._task, run_id=self._run, run_token=self._token,
                                   child_id=uuid.UUID(child_id))

        self._call(go())
