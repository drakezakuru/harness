"""Серверные операции harness (A3): worker, проверочные пресеты, cleanup.

Команда владельца только ПРИНИМАЕТСЯ (`accepted`/`queued`): устойчивая строка `harness_operations` + C0-квитанция. Эффект выполняет
`OperationsExecutor` (отдельный цикл с lease и fence), итог — доказательства в строке: наблюдение, exit status, ссылки на stdout/stderr.
Cleanup preview — синхронная команда: она ничего не удаляет, а фиксирует точный набор кандидатов с отпечатками (inode+байты) и digest.

Блокировки (общий порядок с `workspace_revisions`): node (S) → upload (S для входа проверки / X NOWAIT для cleanup).
Сеть и файлы вне транзакций БД, кроме одной точки: отпечаток и удаление кандидата происходят под upload (X), чтобы параллельный
Task.create/verify/activate не мог пройти между проверкой и удалением.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness.server_runtime import ServerRuntimeError
from harness.workspace_manifest import parse_canonical_bytes
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dontdo.guards import harness_operations as guard
from dontdo.guards.base import GuardViolation
from swarmdeck.core.db import transaction
from swarmdeck.core.models.harness_operations import OPEN_STATES, HarnessOperation
from swarmdeck.core.models.harness_workspace import HarnessWorkspaceRevision
from swarmdeck.runtime import harness_checks
from swarmdeck.services import harness_results, roy_worker_restart, workspace_revisions
from swarmdeck.services.commands import Outcome
from swarmdeck.services.harness_workspace_store import WorkspaceStore, _drop_tree
from swarmdeck.wire.enums import CommandStatus
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard
from swarmdeck.wire.harness_operations import (
    CheckPayload,
    OperationView,
    WorkerPayload,
    WorkerStatus,
    wire_time,
)
from swarmdeck.wire.types import int_to_rev

log = logging.getLogger("swarmdeck.harness_operations")

LEASE_S = 60
HEARTBEAT_S = 15
MAX_ATTEMPTS = 3
APPLY_TIMEOUT_S = 90.0
SETTLE_S = 20.0
SETTLE_POLL_S = 0.5
RECONCILE_WINDOW_S = 180
UNKNOWN_WATCH_S = RECONCILE_WINDOW_S  # то же окно, что блокирует новые команды: позже unknown остаётся «не установлен» как есть
PREVIEW_TTL_S = 3600
IDLE_S = 1.0
MAX_ITEMS = 2000
_FROZEN_NAME = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.g([0-9]{1,18})")
CONTROL_LANE = ("worker.start", "worker.stop", "worker.restart", "cleanup.execute")
CHECK_LANE = tuple(f"check.{name}" for name in guard.PRESETS)


# --- представление ----------------------------------------------------------------------------------------------------

def operation_view(row: HarnessOperation, *, coalesced: bool = False) -> OperationView:
    return OperationView(
        operation_id=str(row.operation_id), server_id=str(row.node_id), kind=row.kind, state=row.state,
        revision=int_to_rev(row.revision), workspace_revision=row.workspace_revision, input_digest=row.input_digest,
        cwd_ref=row.cwd_ref, argv=list(row.argv or []), deadline_s=row.deadline_s, observation=dict(row.observation or {}),
        stdout_ref=row.stdout_ref, stderr_ref=row.stderr_ref, artifacts=list(row.artifacts or []),
        exit_status=row.exit_status, error_code=row.error_code, attempts=row.attempts,
        retry_evidence=list(row.retry_evidence or []),
        preview_id=None if row.preview_id is None else str(row.preview_id),
        queued_at=wire_time(row.queued_at) or "", started_at=wire_time(row.started_at),
        finished_at=wire_time(row.finished_at), coalesced=coalesced,
    )


def _accepted(row: HarnessOperation, *, coalesced: bool = False) -> Outcome:
    return Outcome(
        status=CommandStatus.accepted, entity_type="harness_operation", entity_id=row.operation_id, revision=row.revision,
        operation_id=row.operation_id, result=operation_view(row, coalesced=coalesced).model_dump(mode="json"),
    )


async def get_operation(session: AsyncSession, *, owner_id: uuid.UUID, operation_id: uuid.UUID) -> HarnessOperation:
    """Чужая и несуществующая операции неразличимы."""
    row = await session.scalar(select(HarnessOperation).where(
        HarnessOperation.operation_id == operation_id, HarnessOperation.owner_id == owner_id
    ).execution_options(populate_existing=True))
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return row


async def _advisory(session: AsyncSession, key: str) -> None:
    """Сериализует схлопывание одинаковых команд: транзакционная блокировка по ключу (права на таблицы не нужны)."""
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": key})


async def _open_by_key(session: AsyncSession, key: str) -> HarnessOperation | None:
    return await session.scalar(select(HarnessOperation).where(
        HarnessOperation.coalesce_key == key, HarnessOperation.state.in_(OPEN_STATES)
    ).execution_options(populate_existing=True))


def _insert_values(**values: Any) -> dict[str, Any]:
    return {"operation_id": uuid.uuid4(), "state": "queued", "revision": 1, "attempts": 0, **values}


async def _insert(session: AsyncSession, **values: Any) -> HarnessOperation:
    data = _insert_values(**values)
    await session.execute(pg_insert(HarnessOperation).values(**data))
    row = await session.scalar(select(HarnessOperation).where(
        HarnessOperation.operation_id == data["operation_id"]).execution_options(populate_existing=True))
    assert row is not None
    return row


# --- worker -----------------------------------------------------------------------------------------------------------

async def submit_worker(
    session: AsyncSession, *, owner_id: uuid.UUID, node_id: uuid.UUID, command_id: uuid.UUID, payload: WorkerPayload,
    supported: bool,
) -> Outcome:
    """Принять start/stop/restart. Нет возможности управления — `unsupported_feature`. Одинаковая открытая команда схлопывается."""
    if not supported:
        raise SwarmError(ErrorCode.unsupported_feature)
    await workspace_revisions._owned_node(session, owner_id, node_id)
    key = f"worker:{node_id}"
    await _advisory(session, key)
    kind = f"worker.{payload.action}"
    open_row = await _open_by_key(session, key)
    if open_row is not None:
        if open_row.kind != kind:
            raise SwarmError(ErrorCode.state_conflict, operation_id=str(open_row.operation_id))
        return _accepted(open_row, coalesced=True)
    undecided = await session.scalar(select(HarnessOperation.operation_id).where(
        HarnessOperation.node_id == node_id, HarnessOperation.kind.like("worker.%"), HarnessOperation.state == "unknown",
        HarnessOperation.finished_at > func.now() - func.make_interval(0, 0, 0, 0, 0, 0, RECONCILE_WINDOW_S)))
    if undecided is not None:  # прежний исход ещё не установлен: новая команда поверх него гоняла бы службу вслепую
        raise SwarmError(ErrorCode.operation_unknown, operation_id=str(undecided))
    row = await _insert(session, owner_id=owner_id, node_id=node_id, command_id=command_id, kind=kind, coalesce_key=key,
                        observation={"action": payload.action})
    return _accepted(row)


# --- проверочные пресеты ----------------------------------------------------------------------------------------------

async def submit_check(
    session: AsyncSession, *, owner_id: uuid.UUID, node_id: uuid.UUID, command_id: uuid.UUID, payload: CheckPayload,
    supported: bool,
) -> Outcome:
    """Принять пресет над активной ревизией входа. Ревизия блокируется (S) так же, как при Task.create: cleanup её не снимет."""
    if not supported:
        raise SwarmError(ErrorCode.unsupported_feature)
    try:
        guard.check_preset_name(payload.preset)
        guard.check_deadline(payload.deadline_s)
    except GuardViolation as violation:
        raise error_from_guard(violation) from violation
    await workspace_revisions._owned_node(session, owner_id, node_id)
    ref = payload.workspace_revision
    if ref is None:
        ref = (await workspace_revisions.latest_active_revision(session, owner_id=owner_id, node_id=node_id)).revision_ref
    revision = await workspace_revisions.lock_active_revision(session, owner_id=owner_id, node_id=node_id, ref=ref)
    run_id = None if payload.run_id is None else uuid.UUID(payload.run_id)
    if run_id is not None:
        if payload.preset not in ("git-status", "git-diff"):
            raise SwarmError(ErrorCode.validation_error)
        result = await harness_results.result_row(session, owner_id=owner_id, run_id=run_id)
        if (result.node_id, result.input_revision) != (node_id, ref):
            raise SwarmError(ErrorCode.state_conflict)
    key = f"check:{owner_id}:{node_id}:{payload.preset}:{ref}:{run_id or '-'}"
    await _advisory(session, key)
    open_row = await _open_by_key(session, key)
    if open_row is not None:
        return _accepted(open_row, coalesced=True)
    undecided = await session.scalar(select(HarnessOperation.operation_id).where(
        HarnessOperation.coalesce_key == key, HarnessOperation.state == "unknown"))
    if undecided is not None:
        # No timer or new command proves an old sandbox stopped without effects.
        raise SwarmError(ErrorCode.operation_unknown, operation_id=str(undecided))
    op_id = uuid.uuid4()
    row = await _insert(
        session, operation_id=op_id, owner_id=owner_id, node_id=node_id, command_id=command_id, kind=f"check.{payload.preset}",
        coalesce_key=key, workspace_revision=ref, source_run_id=run_id, input_digest=revision.manifest_sha256,
        cwd_ref=f"operations/{op_id}/work", deadline_s=payload.deadline_s,
        observation={"preset": payload.preset, "workspace_revision": ref})
    return _accepted(row)


# --- cleanup: preview ---------------------------------------------------------------------------------------------------

def _lstat_dir(path: Path) -> os.stat_result | None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise ServerRuntimeError("not_a_directory")
    return info


def fingerprint_path(root: Path, rel: str) -> dict[str, Any] | None:
    """Отпечаток каталога-кандидата: dev+inode корня, число файлов, сумма байт и дайджест (путь, тип, размер, режим, inode, mtime, ctime).

    `None` — каталога нет. Симлинки не разыменовываются; не-каталог — ошибка. Байты не перечитываются: смена содержимого
    без смены inode/размера/mtime невозможна без записи, а любая запись меняет хотя бы mtime."""
    top = _lstat_dir(root / rel)
    if top is None:
        return None
    digest = hashlib.sha256()
    files = total = entries = 0
    stack: list[tuple[Path, str]] = [(root / rel, "")]
    while stack:
        directory, prefix = stack.pop()
        with os.scandir(directory) as scan:
            listing = sorted(scan, key=lambda item: item.name)
        for item in listing:
            entries += 1
            if entries > 200_000:
                raise ServerRuntimeError("too_many_entries")
            info = item.stat(follow_symlinks=False)
            name = prefix + item.name
            kind = stat.S_IFMT(info.st_mode)
            digest.update(f"{name}\0{kind}\0{info.st_size}\0{info.st_mode & 0o7777}\0{info.st_ino}\0{info.st_mtime_ns}\0{info.st_ctime_ns}\n".encode())
            if stat.S_ISDIR(info.st_mode):
                stack.append((Path(item.path), name + "/"))
            else:
                files += 1
                total += info.st_size
    return {"dev": top.st_dev, "ino": top.st_ino, "files": files, "bytes": total, "tree": digest.hexdigest()}


def plan_digest(*, owner_id: uuid.UUID, node_id: uuid.UUID, keep: int, items: list[dict[str, Any]]) -> str:
    body = json.dumps({"owner": str(owner_id), "node": str(node_id), "keep": keep, "items": items},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(body.encode()).hexdigest()


@dataclass(frozen=True)
class CleanupPlan:
    owner_id: uuid.UUID
    node_id: uuid.UUID
    keep: int
    items: list[dict[str, Any]]
    digest: str


def _frozen_dirs(root: Path) -> list[tuple[uuid.UUID, int, str]]:
    found: list[tuple[uuid.UUID, int, str]] = []
    try:
        names = sorted(os.listdir(root / "frozen"))
    except FileNotFoundError:
        return found
    for name in names:
        match = _FROZEN_NAME.fullmatch(name)  # tmp-* — идущий verify, он не кандидат
        if match is not None:
            found.append((uuid.UUID(match.group(1)), int(match.group(2)), name))
    return found


async def plan_cleanup(
    sessionmaker: async_sessionmaker[AsyncSession], store: WorkspaceStore, *, owner_id: uuid.UUID, node_id: uuid.UUID, keep: int,
) -> CleanupPlan:
    """Точный набор кандидатов + отпечатки. Только чтение: ни БД, ни файлы не меняются."""
    async with transaction(sessionmaker) as session:
        await workspace_revisions._owned_node(session, owner_id, node_id)
        pinned = await harness_results.pinned_input_refs(session, owner_id=owner_id, node_id=node_id)
        data = await workspace_revisions.cleanup_candidates(session, owner_id=owner_id, node_id=node_id, keep=keep, pinned=pinned)
    root = Path(store.root)
    items: list[dict[str, Any]] = []
    try:
        for (kind, ref), cand in sorted(data.candidates.items()):
            fingerprint = await asyncio.to_thread(fingerprint_path, root, cand.path)
            if fingerprint is not None:
                items.append({"kind": kind, "ref": ref, "path": cand.path, "fingerprint": fingerprint})
        for upload_id, generation, name in await asyncio.to_thread(_frozen_dirs, root):
            known = data.uploads.get(upload_id)
            if known is None or not workspace_revisions.frozen_is_stale(known[0], known[1], known[2], generation):
                continue
            fingerprint = await asyncio.to_thread(fingerprint_path, root, f"frozen/{name}")
            if fingerprint is not None:
                items.append({"kind": "frozen", "ref": name, "path": f"frozen/{name}", "fingerprint": fingerprint})
    except (OSError, ServerRuntimeError):
        raise SwarmError(ErrorCode.dependency_unavailable) from None
    items.sort(key=lambda item: (item["kind"], item["ref"]))
    try:
        guard.check_cleanup_candidates(items, max_items=MAX_ITEMS)
        guard.check_keep_preserved(sorted(pinned), items)
    except GuardViolation as violation:
        raise error_from_guard(violation) from violation
    return CleanupPlan(owner_id, node_id, keep, items, plan_digest(owner_id=owner_id, node_id=node_id, keep=keep, items=items))


async def submit_cleanup_preview(
    session: AsyncSession, *, plan: CleanupPlan, command_id: uuid.UUID, supported: bool,
) -> Outcome:
    """Фиксирует preview как завершённую операцию: ревизия + digest = то, что исполнит execute (и ничего другого)."""
    if not supported:
        raise SwarmError(ErrorCode.unsupported_feature)
    await workspace_revisions._owned_node(session, plan.owner_id, plan.node_id)
    row = await _insert(
        session, owner_id=plan.owner_id, node_id=plan.node_id, command_id=command_id, kind="cleanup.preview",
        state="completed", finished_at=func.now(), expires_at=func.now() + func.make_interval(0, 0, 0, 0, 0, 0, PREVIEW_TTL_S),
        observation={"digest": plan.digest, "keep": plan.keep, "items": plan.items, "measured_at": wire_time(await _now(session))})
    return Outcome(status=CommandStatus.completed, entity_type="harness_operation", entity_id=row.operation_id,
                   revision=row.revision, operation_id=row.operation_id, result=operation_view(row).model_dump(mode="json"))


async def _now(session: AsyncSession) -> Any:
    return await session.scalar(select(func.clock_timestamp()))


async def submit_cleanup_execute(
    session: AsyncSession, *, owner_id: uuid.UUID, preview_id: uuid.UUID, command_id: uuid.UUID, expected_revision: str,
    preview_digest: str, supported: bool,
) -> Outcome:
    """Принять исполнение РОВНО этого preview. Повтор другой командой возвращает ту же операцию, а не новый набор."""
    if not supported:
        raise SwarmError(ErrorCode.unsupported_feature)
    preview = await session.scalar(select(HarnessOperation).where(
        HarnessOperation.operation_id == preview_id, HarnessOperation.owner_id == owner_id,
        HarnessOperation.kind == "cleanup.preview").with_for_update().execution_options(populate_existing=True))
    if preview is None:
        raise SwarmError(ErrorCode.not_found)
    if int_to_rev(preview.revision) != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(preview.revision))
    if (preview.observation or {}).get("digest") != preview_digest:
        raise SwarmError(ErrorCode.state_conflict)
    existing = await session.scalar(select(HarnessOperation).where(
        HarnessOperation.preview_id == preview_id).execution_options(populate_existing=True))
    if existing is not None:
        return _accepted(existing, coalesced=True)
    if preview.expires_at is not None and preview.expires_at <= await _now(session):
        raise SwarmError(ErrorCode.state_conflict)  # preview устарел: новый набор — только новым preview
    await workspace_revisions._owned_node(session, owner_id, preview.node_id)
    key = f"cleanup:{preview.node_id}"
    await _advisory(session, key)
    other = await _open_by_key(session, key)
    if other is not None:
        raise SwarmError(ErrorCode.state_conflict, operation_id=str(other.operation_id))
    row = await _insert(session, owner_id=owner_id, node_id=preview.node_id, command_id=command_id, kind="cleanup.execute",
                        coalesce_key=key, preview_id=preview_id, observation={"preview_digest": preview_digest})
    return _accepted(row)


# --- исполнитель ------------------------------------------------------------------------------------------------------

def _under(root: Path, rel: str) -> Path:
    """Путь кандидата строго внутри корня реестра и без симлинков в цепочке родителей."""
    path = root / rel
    current = root
    for part in rel.split("/"):
        current = current / part
        if current.is_symlink():
            raise ServerRuntimeError("symlink_in_path")
    if not path.resolve().is_relative_to(root.resolve()):
        raise ServerRuntimeError("outside_root")
    return path


class OperationsExecutor:
    """Исполняет принятые операции. Два независимых цикла: управление службой/cleanup и проверки (долгие не блокируют остановку worker).

    `control` — контроллер службы локального узла `control_node_id` (иначе управление worker не поддерживается: capability явно False).
    `runs_dir` — корень приватных рабочих копий проверок (вне корня реестра).
    Проверки требуют отдельного доверенного `check_launcher`; одного каталога недостаточно. Каждое изменение строки — под fence `claim_token`."""

    def __init__(
        self, sessionmaker: async_sessionmaker[AsyncSession], store: WorkspaceStore, *, runs_dir: Path | None,
        control: roy_worker_restart.ServiceControl | None = None, control_node_id: uuid.UUID | None = None,
        lease_s: int = LEASE_S, heartbeat_s: float = HEARTBEAT_S, apply_timeout_s: float = APPLY_TIMEOUT_S,
        settle_s: float = SETTLE_S, idle_s: float = IDLE_S,
        check_launcher: harness_checks.CheckLauncher | None = None,
    ) -> None:
        self.sessionmaker, self.store, self.control, self.control_node_id = sessionmaker, store, control, control_node_id
        self.check_launcher = check_launcher
        self.runs_dir = None if runs_dir is None else Path(runs_dir)
        if self.runs_dir is not None:
            if not self.runs_dir.is_absolute() or self.runs_dir.resolve().is_relative_to(Path(store.root).resolve()):
                raise ValueError("runs_dir must be an absolute path outside the workspace store")
            self.runs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lease_s, self.heartbeat_s, self.apply_timeout_s = lease_s, heartbeat_s, apply_timeout_s
        self.settle_s, self.idle_s = settle_s, idle_s
        self._stopping = False

    # capabilities ------------------------------------------------------------------------------------------------------
    def supports_worker(self, node_id: uuid.UUID) -> bool:
        return self.control is not None and self.control_node_id == node_id

    @property
    def supports_checks(self) -> bool:
        return self.runs_dir is not None and self.check_launcher is not None

    @property
    def supports_cleanup(self) -> bool:
        return True

    async def observe_worker(self, node_id: uuid.UUID) -> WorkerStatus:
        """Наблюдаемое состояние службы. `unavailable` (нельзя спросить) отличается от `inactive` (служба остановлена)."""
        if not self.supports_worker(node_id):
            return WorkerStatus(supported=False, state="unavailable", observed_at=None, detail="no_control_capability")
        assert self.control is not None
        seen = await self.control.observe()
        return WorkerStatus(supported=True, state=seen.state, observed_at=wire_time(seen.observed_at), detail=seen.detail)  # type: ignore[arg-type]

    # цикл --------------------------------------------------------------------------------------------------------------
    def stop(self) -> None:
        self._stopping = True

    async def run(self) -> None:
        lanes = [self._loop(CONTROL_LANE)]
        if self.supports_checks:
            lanes.append(self._loop(CHECK_LANE))
        await asyncio.gather(*lanes)

    async def _loop(self, kinds: tuple[str, ...]) -> None:
        while not self._stopping:
            try:
                worked = await self.tick(kinds)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — цикл не умирает от одной операции; детали — только класс ошибки
                log.error("operations executor: %s", type(exc).__name__)
                worked = False
            if not worked:
                await asyncio.sleep(self.idle_s)

    async def tick(self, kinds: tuple[str, ...] | None = None) -> bool:
        """Один проход: восстановление брошенных, сверка unknown, одна операция. True — что-то сделано."""
        kinds = kinds or (CONTROL_LANE + (CHECK_LANE if self.supports_checks else ()))
        did = await self._recover(kinds)
        if any(kind.startswith("worker.") for kind in kinds):
            did = await self._reconcile_unknown() or did
        claimed = await self._claim(kinds)
        if claimed is None:
            return did
        op_id, token, kind = claimed
        await self._execute(op_id, token, kind)
        return True

    async def _claim(self, kinds: tuple[str, ...]) -> tuple[uuid.UUID, uuid.UUID, str] | None:
        async with transaction(self.sessionmaker) as session:
            stmt = select(HarnessOperation).where(
                HarnessOperation.state == "queued", HarnessOperation.kind.in_(kinds)
            ).order_by(HarnessOperation.queued_at).limit(1).with_for_update(skip_locked=True)
            row = await session.scalar(stmt.execution_options(populate_existing=True))
            while row is not None and row.kind.startswith("worker.") and not self.supports_worker(row.node_id):
                # Чужой узел: этот процесс не управляет его службой и не должен её трогать; операция остаётся в очереди.
                kinds = tuple(k for k in kinds if not k.startswith("worker."))
                if not kinds:
                    return None
                row = await session.scalar(select(HarnessOperation).where(
                    HarnessOperation.state == "queued", HarnessOperation.kind.in_(kinds)
                ).order_by(HarnessOperation.queued_at).limit(1).with_for_update(skip_locked=True).execution_options(
                    populate_existing=True))
            if row is None:
                return None
            token = uuid.uuid4()
            row.state, row.claim_token, row.attempts = "running", token, row.attempts + 1
            row.lease_until = func.now() + func.make_interval(0, 0, 0, 0, 0, 0, self.lease_s)
            row.started_at = row.started_at or func.now()
            row.revision, row.updated_at = row.revision + 1, func.now()
            await session.flush()
            return row.operation_id, token, row.kind

    async def _recover(self, kinds: tuple[str, ...]) -> bool:
        """Операция с истёкшим lease: исполнитель умер. Эффект worker/check неизвестен (unknown); только cleanup можно повторить."""
        did = False
        async with transaction(self.sessionmaker) as session:
            rows = (await session.scalars(select(HarnessOperation).where(
                HarnessOperation.state == "running", HarnessOperation.lease_until < func.now(),
                HarnessOperation.kind.in_(kinds)).limit(20).with_for_update(skip_locked=True)
                .execution_options(populate_existing=True))).all()
            for row in rows:
                did = True
                evidence = [*(row.retry_evidence or []), {"attempt": row.attempts, "reason": "lease_expired"}]
                row.retry_evidence = evidence
                row.claim_token, row.lease_until = None, None
                row.revision, row.updated_at = row.revision + 1, func.now()
                if row.kind.startswith(("worker.", "check.")):
                    # A lost check lease does not prove sandbox termination or absence of effects.
                    row.state, row.error_code, row.finished_at = "unknown", "lease_expired", func.now()
                elif row.attempts >= MAX_ATTEMPTS:
                    row.state, row.error_code, row.finished_at = "failed", "attempts_exhausted", func.now()
                else:
                    row.state = "queued"
        return did

    async def _reconcile_unknown(self) -> bool:
        """unknown → completed/failed только по НОВОМУ наблюдению службы; иначе остаётся unknown."""
        async with transaction(self.sessionmaker) as session:
            ids = (await session.scalars(select(HarnessOperation.operation_id).where(
                HarnessOperation.state == "unknown", HarnessOperation.kind.like("worker.%"),
                HarnessOperation.finished_at > func.now() - func.make_interval(0, 0, 0, 0, 0, 0, UNKNOWN_WATCH_S),
            ).order_by(HarnessOperation.finished_at.desc()).limit(5))).all()
        did = False
        for op_id in ids:
            async with transaction(self.sessionmaker) as session:
                row = await session.scalar(select(HarnessOperation).where(
                    HarnessOperation.operation_id == op_id, HarnessOperation.state == "unknown"
                ).with_for_update(skip_locked=True).execution_options(populate_existing=True))
                if row is None or not self.supports_worker(row.node_id):
                    continue
                assert self.control is not None
                seen = await self.control.observe()
                action = row.kind.split(".", 1)[1]
                before = (row.observation or {}).get("before")
                prior = None if not before else roy_worker_restart.ServiceObservation(
                    before.get("state", "unavailable"), before.get("pid"), before.get("enter_ts"), seen.observed_at)
                if seen.state == "unavailable":
                    continue
                if action == "restart" and prior is None:
                    continue  # без снимка «до» смену старта не доказать
                if roy_worker_restart.goal_reached(action, prior, seen):
                    row.state, row.error_code = "completed", None
                else:
                    continue
                row.observation = {**(row.observation or {}), "after": seen.as_dict(), "reconciled": True}
                row.revision, row.updated_at = row.revision + 1, func.now()
                did = True
        return did

    # общие шаги ---------------------------------------------------------------------------------------------------------
    async def _heartbeat(self, op_id: uuid.UUID, token: uuid.UUID) -> None:
        while True:
            await asyncio.sleep(self.heartbeat_s)
            async with transaction(self.sessionmaker) as session:
                done = (await session.execute(update(HarnessOperation).where(
                    HarnessOperation.operation_id == op_id, HarnessOperation.claim_token == token,
                    HarnessOperation.state == "running",
                ).values(lease_until=func.now() + func.make_interval(0, 0, 0, 0, 0, 0, self.lease_s)))).rowcount
            if not done:
                return

    async def _note(self, op_id: uuid.UUID, token: uuid.UUID, **observation: Any) -> bool:
        """Дописывает наблюдение под fence (намерение до эффекта, прогресс). False — lease потерян."""
        async with transaction(self.sessionmaker) as session:
            row = await self._owned(session, op_id, token)
            if row is None:
                return False
            row.observation = {**(row.observation or {}), **observation}
            row.revision, row.updated_at = row.revision + 1, func.now()
            return True

    @staticmethod
    async def _owned(session: AsyncSession, op_id: uuid.UUID, token: uuid.UUID) -> HarnessOperation | None:
        return await session.scalar(select(HarnessOperation).where(
            HarnessOperation.operation_id == op_id, HarnessOperation.claim_token == token,
            HarnessOperation.state == "running").with_for_update().execution_options(populate_existing=True))

    async def _finish(
        self, op_id: uuid.UUID, token: uuid.UUID, state: str, *, error_code: str | None = None, exit_status: int | None = None,
        observation: dict[str, Any] | None = None, stdout_ref: str | None = None, stderr_ref: str | None = None,
        artifacts: list[dict[str, Any]] | None = None,
    ) -> bool:
        try:
            for ref in (stdout_ref, stderr_ref, *[a.get("ref") for a in artifacts or []]):
                if ref is not None:
                    guard.check_output_ref(ref)
        except GuardViolation:
            state, error_code, stdout_ref, stderr_ref, artifacts = "failed", "output_ref_rejected", None, None, []
        async with transaction(self.sessionmaker) as session:
            row = await self._owned(session, op_id, token)
            if row is None:
                log.warning("operations executor: lease lost, result dropped")
                return False
            merged = {**(row.observation or {}), **(observation or {})}
            if isinstance(merged.get("argv"), list):
                row.argv = [str(item) for item in merged["argv"]][:guard.MAX_ARGV]
            if state == "completed":
                try:
                    guard.check_completion_evidence(row.kind, merged, exit_status)
                except GuardViolation:
                    state, error_code = "unknown", "evidence_missing"
            row.state, row.error_code, row.exit_status = state, error_code, exit_status
            row.observation, row.stdout_ref, row.stderr_ref = merged, stdout_ref, stderr_ref
            if artifacts is not None:
                row.artifacts = artifacts
            row.claim_token, row.lease_until, row.finished_at = None, None, func.now()
            row.revision, row.updated_at = row.revision + 1, func.now()
            return True

    async def _execute(self, op_id: uuid.UUID, token: uuid.UUID, kind: str) -> None:
        beat = asyncio.create_task(self._heartbeat(op_id, token))
        try:
            if kind.startswith("worker."):
                await self._run_worker(op_id, token, kind.split(".", 1)[1])
            elif kind.startswith("check."):
                await self._run_check(op_id, token)
            else:
                await self._run_cleanup(op_id, token)
        except asyncio.CancelledError:
            raise  # lease истечёт; _recover решит судьбу по виду операции
        except SwarmError as err:
            await self._finish(op_id, token, "failed", error_code=err.code.value)
        except Exception as exc:  # noqa: BLE001
            log.error("operation %s failed: %s", kind, type(exc).__name__)
            state = "unknown" if kind.startswith(("worker.", "check.")) else "failed"
            await self._finish(op_id, token, state, error_code="executor_error", observation={"exception": type(exc).__name__})
        finally:
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)

    # worker ---------------------------------------------------------------------------------------------------------
    async def _settle(self, action: str, before: roy_worker_restart.ServiceObservation | None) -> roy_worker_restart.ServiceObservation:
        assert self.control is not None
        waited = 0.0
        seen = await self.control.observe()
        while not roy_worker_restart.goal_reached(action, before, seen) and waited < self.settle_s:
            await asyncio.sleep(SETTLE_POLL_S)
            waited += SETTLE_POLL_S
            seen = await self.control.observe()
        return seen

    async def _run_worker(self, op_id: uuid.UUID, token: uuid.UUID, action: str) -> None:
        assert self.control is not None
        before = await self.control.observe()
        if before.state == "unavailable":  # спросить нельзя: до эффекта, ничего не трогаем
            await self._finish(op_id, token, "failed", error_code="service_unavailable", observation={"before": before.as_dict()})
            return
        if not await self._note(op_id, token, before=before.as_dict(), intent=action):  # намерение записано ДО эффекта
            return
        if action != "restart" and roy_worker_restart.goal_reached(action, None, before):
            await self._finish(op_id, token, "completed", observation={"after": before.as_dict(), "noop": True})
            return
        applied = "ok"
        try:
            await asyncio.wait_for(self.control.apply(action), self.apply_timeout_s)
        except (TimeoutError, roy_worker_restart.ControlTimeout):
            applied = "timeout"
        except roy_worker_restart.ControlRefused as refused:
            after = await self.control.observe()
            await self._finish(op_id, token, "failed", error_code=refused.code,
                               observation={"after": after.as_dict(), "applied": "refused"})
            return
        after = await self._settle(action, before)
        evidence = {"after": after.as_dict(), "applied": applied}
        if roy_worker_restart.goal_reached(action, before, after):
            await self._finish(op_id, token, "completed", observation=evidence)
        elif applied == "timeout" or after.state in ("unavailable", "activating", "deactivating"):
            await self._finish(op_id, token, "unknown", error_code="outcome_unobserved" if applied == "ok" else "control_timeout",
                               observation=evidence)
        else:
            await self._finish(op_id, token, "failed", error_code="goal_not_observed", observation=evidence)

    # проверки ---------------------------------------------------------------------------------------------------------
    async def _run_check(self, op_id: uuid.UUID, token: uuid.UUID) -> None:
        # Recheck at execution, including explicitly selected lanes and old queued operations.
        if not self.supports_checks:
            await self._finish(op_id, token, "failed", error_code="unavailable_sandbox_unconfigured",
                               observation={"isolation": "unavailable", "spawned": False})
            return
        assert self.runs_dir is not None
        async with transaction(self.sessionmaker) as session:
            row = await self._owned(session, op_id, token)
            if row is None:
                return  # unknown/completed/lost-fence operations must never execute again
            assert row.workspace_revision is not None and row.input_digest is not None
            revision = await session.scalar(select(HarnessWorkspaceRevision).where(
                HarnessWorkspaceRevision.revision_ref == row.workspace_revision, HarnessWorkspaceRevision.owner_id == row.owner_id))
            result = None
            if row.source_run_id is not None:
                result = await harness_results.result_row(session, owner_id=row.owner_id, run_id=row.source_run_id)
            preset, deadline = row.kind.split(".", 1)[1], row.deadline_s or 120
            owner_id, node_id = row.owner_id, row.node_id
            run_id = row.source_run_id
            deleted = list(result.deleted) if result is not None else []
        if revision is None:
            await self._finish(op_id, token, "failed", error_code="revision_missing")
            return
        manifest = parse_canonical_bytes(bytes(revision.manifest))
        overlay = None if run_id is None else Path(self.store.root) / harness_results.remote_path(owner_id, node_id, run_id)
        outcome = await harness_checks.run_check(
            preset=preset, source=self.store.published_path(revision.revision_ref), manifest=manifest, input_digest=row.input_digest,
            work_root=self.runs_dir / "checks" / str(op_id), out_root=Path(self.store.root), out_prefix=f"operations/{op_id}",
            deadline_s=deadline, overlay=overlay, deleted=deleted, launcher=self.check_launcher)
        if outcome.status == "completed":
            await self._finish(op_id, token, "completed", exit_status=outcome.exit_status, observation=outcome.observation,
                               stdout_ref=outcome.stdout_ref, stderr_ref=outcome.stderr_ref, artifacts=outcome.artifacts)
            return
        code = f"unavailable_{outcome.error_code}" if outcome.status == "unavailable" else (outcome.error_code or "check_failed")
        await self._finish(op_id, token, "failed", error_code=code, exit_status=outcome.exit_status,
                           observation=outcome.observation, stdout_ref=outcome.stdout_ref, stderr_ref=outcome.stderr_ref,
                           artifacts=outcome.artifacts)

    # cleanup execute ---------------------------------------------------------------------------------------------------
    def _owner_upload(self, item: dict[str, Any], data: workspace_revisions.CleanupData) -> uuid.UUID | None:
        kind, ref = item["kind"], item["ref"]
        if kind == "frozen":
            match = _FROZEN_NAME.fullmatch(ref)
            return None if match is None else uuid.UUID(match.group(1))
        cand = data.candidates.get((kind, ref))
        return None if cand is None else cand.upload_id

    async def _cleanup_item(self, op_id: uuid.UUID, owner_id: uuid.UUID, node_id: uuid.UUID, keep: int, item: dict[str, Any]) -> dict[str, Any]:
        """Один кандидат: под замком upload (X, NOWAIT) заново сверить БД и отпечаток, затем снять/удалить. Итог — по элементу."""
        kind, ref, path = item["kind"], item["ref"], item["path"]
        result = {"kind": kind, "ref": ref, "path": path}
        root = Path(self.store.root)
        try:
            guard.check_cleanup_item(item)
        except GuardViolation:
            return {**result, "status": "conflict", "reason": "item_not_allowed"}
        # Замок upload нужен до пересчёта, но upload известен только из свежих данных: сначала читаем, потом блокируем и перепроверяем.
        async with transaction(self.sessionmaker) as session:
            probe = await workspace_revisions.cleanup_candidates(
                session, owner_id=owner_id, node_id=node_id, keep=keep, pinned=set())
        upload_id = self._owner_upload(item, probe)
        if upload_id is None:
            return {**result, "status": "conflict", "reason": "not_a_candidate"}
        try:
            async with transaction(self.sessionmaker) as session:
                await workspace_revisions._owned_node(session, owner_id, node_id)
                locked = await workspace_revisions.lock_upload_for_cleanup(session, owner_id=owner_id, upload_id=upload_id)
                if locked != "ok":
                    return {**result, "status": "conflict",
                            "reason": "locked_by_concurrent_command" if locked == "locked" else "foreign_or_unknown_ref"}
                pinned = await harness_results.pinned_input_refs(session, owner_id=owner_id, node_id=node_id)
                data = await workspace_revisions.cleanup_candidates(
                    session, owner_id=owner_id, node_id=node_id, keep=keep, pinned=pinned)
                if kind == "frozen":
                    match = _FROZEN_NAME.fullmatch(ref)
                    known = data.uploads.get(upload_id)
                    if match is None or known is None or not workspace_revisions.frozen_is_stale(
                            known[0], known[1], known[2], int(match.group(2))):
                        return {**result, "status": "conflict", "reason": "no_longer_a_candidate"}
                elif (kind, ref) not in data.candidates or data.candidates[(kind, ref)].path != path:
                    reason = "in_use" if ref in pinned else "no_longer_a_candidate"
                    return {**result, "status": "conflict", "reason": reason}
                current = await asyncio.to_thread(fingerprint_path, root, path)
                if current is None:
                    return {**result, "status": "conflict", "reason": "already_absent"}
                if current != item["fingerprint"]:
                    return {**result, "status": "conflict", "reason": "changed_since_preview"}
                target = _under(root, path)
                if kind == "revision":
                    await workspace_revisions.retire_revision(
                        session, owner_id=owner_id, node_id=node_id, ref=ref, operation_id=op_id)
                    await session.flush()
                if kind != "revision":  # revision удаляется ПОСЛЕ фиксации снятия (ниже)
                    await asyncio.to_thread(_drop_tree, target)
                    if await asyncio.to_thread(os.path.lexists, target):
                        return {**result, "status": "unknown", "reason": "delete_incomplete"}
        except (OSError, ServerRuntimeError) as exc:
            return {**result, "status": "unknown", "reason": type(exc).__name__}
        if kind == "revision":
            # Снятие закоммичено и необратимо: новых ссылок на ревизию не будет, байты можно убирать вне транзакции.
            try:
                await asyncio.to_thread(_drop_tree, _under(root, path))
            except (OSError, ServerRuntimeError) as exc:
                return {**result, "status": "unknown", "reason": type(exc).__name__}
            if await asyncio.to_thread(os.path.lexists, root / path):
                return {**result, "status": "unknown", "reason": "delete_incomplete"}
        return {**result, "status": "completed", "freed_bytes": item["fingerprint"]["bytes"]}

    async def _run_cleanup(self, op_id: uuid.UUID, token: uuid.UUID) -> None:
        async with transaction(self.sessionmaker) as session:
            row = await session.get(HarnessOperation, op_id, populate_existing=True)
            assert row is not None and row.preview_id is not None
            preview = await session.get(HarnessOperation, row.preview_id, populate_existing=True)
            assert preview is not None
            owner_id, node_id = row.owner_id, row.node_id
            observed = dict(preview.observation or {})
            already = list((row.observation or {}).get("items") or [])
        items, keep = list(observed.get("items") or []), int(observed.get("keep") or 0)
        if plan_digest(owner_id=owner_id, node_id=node_id, keep=keep, items=items) != observed.get("digest"):
            await self._finish(op_id, token, "failed", error_code="preview_digest_mismatch")
            return
        done = {entry["path"]: entry for entry in already}  # повтор после падения не повторяет завершённые элементы
        results: list[dict[str, Any]] = []
        for item in items:
            if item["path"] in done and done[item["path"]]["status"] == "completed":
                results.append(done[item["path"]])
                continue
            results.append(await self._cleanup_item(op_id, owner_id, node_id, keep, item))
            if not await self._note(op_id, token, items=results):
                return
        counts = {name: sum(1 for entry in results if entry["status"] == name) for name in ("completed", "conflict", "unknown")}
        await self._finish(op_id, token, "completed", observation={
            "items": results, "counts": counts, "digest": observed.get("digest"),
            "freed_bytes": sum(entry.get("freed_bytes", 0) for entry in results)})


def wire_now(value: Any) -> str:
    return wire_time(value) or ""


async def db_clock(session: AsyncSession) -> Any:
    return await _now(session)
