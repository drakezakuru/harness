"""Реестр рабочих снимков harness (A2): register, status, verify, activate, reconcile.

Манифест лишь заявляет, что клиент держит; он не доказывает наличие байт на сервере. Register создаёт
операцию `registered`; `verified/active` записывается только после того, как сервер сам прочитал байты
(`harness_workspace_store`) и сверил полный manifest.

Verify и activate состоят из трёх шагов, чтобы долгое чтение файлов не держало транзакцию БД:
`plan_*` (короткая транзакция: проверка owner/revision, фиксация поколения), файловая часть вне
транзакции, и `complete_*` — обработчик C0-команды, который под блокировкой строки сверяет
поколение/revision (fence) и пишет итог. Вызывающий владеет транзакцией и подставляет owner из аутентификации.
Порядок блокировок: node (S) → upload (X); `lock_active_revision` берёт upload (S), строку revision только читает.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from harness.workspace_manifest import (
    MANIFEST_FORMAT,
    ManifestError,
    canonical_bytes,
    digest_of_bytes,
    parse_canonical_bytes,
    parse_entries,
    totals,
)
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dontdo.guards import harness_workspace as guard
from dontdo.guards.base import GuardViolation
from swarmdeck.core.db import transaction
from swarmdeck.core.models.harness_operations import HarnessRevisionRetirement
from swarmdeck.core.models.harness_workspace import HarnessUploadOperation, HarnessWorkspaceRevision
from swarmdeck.core.models.roy_control import RoyNode
from swarmdeck.services.commands import Outcome
from swarmdeck.services.harness_workspace_store import Finding, StoreError, WorkspaceStore
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard
from swarmdeck.wire.harness_workspace import (
    RegisterUploadPayload,
    TransportDescriptor,
    UploadStatus,
)
from swarmdeck.wire.types import int_to_rev

STAGING_TTL_HOURS = 24
# Дольше этого срока `verifying` считается брошенным (процесс умер): новый verify берёт поколение себе.
VERIFY_LEASE = timedelta(minutes=5)
VERIFYABLE = ("registered", "staging", "verified")
# Непрозрачное имя доверенного resolver: он сам определяет корень и ссылку на ключ.
CREDENTIAL_RESOLVER = "roy-node-ssh-v1"


def status_view(row: HarnessUploadOperation) -> UploadStatus:
    return UploadStatus(
        upload_id=str(row.upload_id),
        revision=int_to_rev(row.revision),
        server_id=str(row.node_id),
        state=row.state,
        staging_id=row.staging_id,
        manifest_sha256=row.manifest_sha256,
        verified_manifest_sha256=row.verified_manifest_sha256,
        files_count=row.files_count,
        total_bytes=row.total_bytes,
        # Ссылка на ревизию существует только у активной операции (CHECK в БД).
        workspace_revision=row.workspace_revision_ref if row.state == "active" else None,
        error_code=row.error_code,
    )


async def _owned_node(session: AsyncSession, owner_id: uuid.UUID, node_id: uuid.UUID) -> Any:
    """Чужой, отсутствующий и NULL-owner узел неразличимы: not_found. Секретные колонки не читаются."""
    node = (
        await session.execute(
            select(
                RoyNode.node_id, RoyNode.host, RoyNode.ssh_user, RoyNode.ssh_port, RoyNode.ssh_fingerprint,
                RoyNode.enabled, RoyNode.approval_state,
            )
            .where(RoyNode.node_id == node_id, RoyNode.owner_id == owner_id)
            .with_for_update(read=True)
        )
    ).first()
    if node is None:
        raise SwarmError(ErrorCode.not_found)
    if not node.enabled or node.approval_state != "active":
        raise SwarmError(ErrorCode.state_conflict)
    return node


def _descriptor(node: Any, *, owner_id: uuid.UUID, staging_id: str, locator: str) -> TransportDescriptor:
    descriptor = TransportDescriptor(
        node_id=str(node.node_id), host=node.host or "", user=node.ssh_user or "", port=node.ssh_port,
        fingerprint=node.ssh_fingerprint or "", staging_locator=locator, staging_id=staging_id,
        credential_resolver=CREDENTIAL_RESOLVER,
    )
    try:
        guard.check_transport_descriptor(descriptor.model_dump())
    except GuardViolation:
        # Профиль узла непригоден для передачи (нет закреплённого fingerprint, плохой host): это состояние узла.
        raise SwarmError(ErrorCode.state_conflict) from None
    return descriptor


def _checked_manifest(payload: RegisterUploadPayload) -> tuple[bytes, str]:
    """Сервер сам считает digest и счётчики; заявленные клиентом должны совпасть, политика — в guard."""
    try:
        entries = parse_entries(payload.manifest_dicts())
        data = canonical_bytes(entries)
    except ManifestError:
        raise SwarmError(ErrorCode.validation_error) from None
    count, total = totals(entries)
    dicts = [entry.as_dict() for entry in entries]
    try:
        guard.check_manifest_totals(
            dicts, files_count=payload.files_count, total_bytes=payload.total_bytes,
            manifest_sha256=payload.manifest_sha256, computed_sha256=digest_of_bytes(data),
        )
    except GuardViolation as violation:
        raise error_from_guard(violation) from violation
    if (count, total) != (payload.files_count, payload.total_bytes):
        raise SwarmError(ErrorCode.validation_error)
    return data, digest_of_bytes(data)


async def register_upload(
    session: AsyncSession, *, owner_id: uuid.UUID, command_id: uuid.UUID, payload: RegisterUploadPayload
) -> Outcome:
    """Создаёт upload-операцию `registered` со своим staging. Повтор command_id+manifest — та же операция."""
    data, digest = _checked_manifest(payload)
    node = await _owned_node(session, owner_id, uuid.UUID(payload.server_id))
    entries = parse_entries(payload.manifest_dicts())
    upload_id = uuid.uuid4()
    staging_id = f"stg-{uuid.uuid4().hex}"
    locator = guard.check_staging_locator(f"{owner_id}/{node.node_id}/{staging_id}", staging_id=staging_id)
    # Узел без закреплённого fingerprint/host отклоняется до INSERT: строки для непередаваемой операции нет.
    _descriptor(node, owner_id=owner_id, staging_id=staging_id, locator=locator)
    inserted = (
        await session.execute(
            pg_insert(HarnessUploadOperation)
            .values(
                upload_id=upload_id, owner_id=owner_id, node_id=node.node_id, command_id=command_id,
                state="registered", revision=1, staging_id=staging_id, staging_locator=locator,
                manifest=data, manifest_format=MANIFEST_FORMAT, manifest_sha256=digest,
                files_count=len(entries), total_bytes=sum(entry.size for entry in entries),
                expires_at=func.now() + func.make_interval(0, 0, 0, 0, STAGING_TTL_HOURS),
            )
            .on_conflict_do_nothing(index_elements=[HarnessUploadOperation.owner_id, HarnessUploadOperation.command_id])
            .returning(HarnessUploadOperation.upload_id)
        )
    ).first()
    row = await session.scalar(
        select(HarnessUploadOperation)
        .where(HarnessUploadOperation.owner_id == owner_id, HarnessUploadOperation.command_id == command_id)
        .execution_options(populate_existing=True)
    )
    assert row is not None
    if inserted is None and (row.manifest_sha256 != digest or row.node_id != node.node_id):
        # Тот же command_id с другим содержимым — не новое staging, а конфликт идемпотентности.
        raise SwarmError(ErrorCode.idempotency_conflict)
    descriptor = _descriptor(node, owner_id=owner_id, staging_id=row.staging_id, locator=row.staging_locator)
    view = status_view(row)
    return Outcome(
        entity_type="harness_upload", entity_id=row.upload_id, revision=row.revision,
        operation_id=row.upload_id,
        result={**view.model_dump(mode="json"), "transport_descriptor": descriptor.model_dump(mode="json")},
    )


async def get_upload(
    session: AsyncSession, *, owner_id: uuid.UUID, upload_id: uuid.UUID, lock: bool = False
) -> HarnessUploadOperation:
    """Owner-scoped lookup: чужая и несуществующая операции неразличимы."""
    stmt = select(HarnessUploadOperation).where(
        HarnessUploadOperation.upload_id == upload_id, HarnessUploadOperation.owner_id == owner_id
    )
    row = await session.scalar(stmt.with_for_update() if lock else stmt)
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return row


async def upload_status(session: AsyncSession, *, owner_id: uuid.UUID, upload_id: uuid.UUID) -> UploadStatus:
    return status_view(await get_upload(session, owner_id=owner_id, upload_id=upload_id))


async def lock_upload_at_revision(
    session: AsyncSession, *, owner_id: uuid.UUID, upload_id: uuid.UUID, expected_revision: str
) -> HarnessUploadOperation:
    """Точка входа для verify/activate stage03: блокировка строки и сверка revision (иначе stale_revision)."""
    row = await get_upload(session, owner_id=owner_id, upload_id=upload_id, lock=True)
    if int_to_rev(row.revision) != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(row.revision))
    return row



# --- stage03: verify / activate / reconcile --------------------------------------------------


@dataclass(frozen=True)
class VerifyPlan:
    """Результат короткой транзакции: поколение, на которое теперь опираются файловая часть и итог."""

    owner_id: uuid.UUID
    upload_id: uuid.UUID
    generation: int
    revision: int  # revision строки ПОСЛЕ фиксации поколения: итог обязан застать именно её
    locator: str
    staging_id: str
    entries: tuple[Any, ...]


@dataclass(frozen=True)
class ActivatePlan:
    owner_id: uuid.UUID
    upload_id: uuid.UUID
    generation: int
    revision: int
    ref: str
    digest: str
    entries: tuple[Any, ...]
    already_active: bool = False


@dataclass(frozen=True)
class Staged:
    """Итог чтения staging: `finding` и имя временной приватной копии (только при ok)."""

    finding: Finding
    tmp: str | None


async def _lock_chain(session: AsyncSession, owner_id: uuid.UUID, upload_id: uuid.UUID) -> HarnessUploadOperation:
    """Порядок блокировок: node (S) → upload (X). Чужой/неизвестный upload и узел — not_found."""
    probe = await get_upload(session, owner_id=owner_id, upload_id=upload_id)
    await _owned_node(session, owner_id, probe.node_id)
    row = await session.scalar(
        select(HarnessUploadOperation)
        .where(HarnessUploadOperation.upload_id == upload_id, HarnessUploadOperation.owner_id == owner_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return row


def _fence_revision(row: HarnessUploadOperation, expected: int | str) -> None:
    current = int_to_rev(row.revision)
    wanted = expected if isinstance(expected, str) else int_to_rev(expected)
    if current != wanted:
        raise SwarmError(ErrorCode.stale_revision, current_revision=current)


def _touch(row: HarnessUploadOperation) -> None:
    row.revision = row.revision + 1
    row.updated_at = func.now()


async def _db_now(session: AsyncSession) -> Any:
    return await session.scalar(select(func.now()))


def _entries_of(row: HarnessUploadOperation) -> tuple[Any, ...]:
    try:
        entries = parse_canonical_bytes(bytes(row.manifest))
    except ManifestError:
        raise SwarmError(ErrorCode.state_conflict) from None
    if digest_of_bytes(bytes(row.manifest)) != row.manifest_sha256:
        raise SwarmError(ErrorCode.state_conflict)
    return entries


async def plan_verify(
    sessionmaker: async_sessionmaker[AsyncSession], *, owner_id: uuid.UUID, upload_id: uuid.UUID,
    expected_revision: str,
) -> VerifyPlan:
    """Замораживает поколение операции (короткая транзакция, fence по revision) до чтения файлов."""
    async with transaction(sessionmaker) as session:
        row = await _lock_chain(session, owner_id, upload_id)
        _fence_revision(row, expected_revision)
        now = await _db_now(session)
        if row.state == "verifying":
            if row.frozen_at is not None and now - row.frozen_at < VERIFY_LEASE:
                raise SwarmError(ErrorCode.state_conflict)  # другой verify ещё владеет поколением
        elif row.state not in VERIFYABLE:
            raise SwarmError(ErrorCode.state_conflict)
        if row.expires_at is not None and row.expires_at <= now:
            raise SwarmError(ErrorCode.state_conflict)
        entries = _entries_of(row)
        row.generation = row.generation + 1
        row.frozen_generation, row.frozen_at = row.generation, func.now()
        # Прежние свидетельства относились к другому поколению и не переносятся.
        row.verified_generation = row.verified_manifest_sha256 = row.verified_at = row.error_code = None
        row.state = "verifying"
        _touch(row)
        await session.flush()
        return VerifyPlan(
            owner_id=owner_id, upload_id=row.upload_id, generation=row.generation, revision=row.revision,
            locator=row.staging_locator, staging_id=row.staging_id, entries=entries,
        )


def read_staging(store: WorkspaceStore, plan: VerifyPlan) -> Staged:
    """Файловая часть verify (блокирующая, вне транзакции БД): фактические байты → приватная копия."""
    try:
        finding, tmp = store.stage_copy(plan.locator, plan.staging_id, plan.entries)
    except (OSError, StoreError, ManifestError) as exc:
        raise SwarmError(ErrorCode.dependency_unavailable) from exc
    return Staged(finding, tmp)


def _release(row: HarnessUploadOperation, plan: VerifyPlan, code: str) -> bool:
    """Возвращает поколение в staging, но только если строку не успел сменить другой участник (fence)."""
    if (row.state, row.generation, row.revision) != ("verifying", plan.generation, plan.revision):
        return False
    row.state, row.error_code = "staging", code
    row.frozen_generation = row.frozen_at = None
    _touch(row)
    return True


async def abort_verify(sessionmaker: async_sessionmaker[AsyncSession], plan: VerifyPlan, code: str) -> None:
    """Инфраструктурный сбой файловой части: verified не выдаётся, операция снова пригодна для verify."""
    async with transaction(sessionmaker) as session:
        row = await _lock_chain(session, plan.owner_id, plan.upload_id)
        _release(row, plan, code)


async def complete_verify(
    session: AsyncSession, store: WorkspaceStore, *, plan: VerifyPlan, staged: Staged
) -> Outcome:
    """Обработчик C0-команды verify: итог чтения применяется только к тому поколению, которое читали."""
    row = await _lock_chain(session, plan.owner_id, plan.upload_id)
    if (row.state, row.generation, row.revision) != ("verifying", plan.generation, plan.revision):
        if staged.tmp is not None:
            store.discard_tmp(staged.tmp)
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(row.revision))
    finding = staged.finding
    if finding.ok and finding.digest == row.manifest_sha256 and staged.tmp is not None:
        try:
            store.promote_frozen(staged.tmp, row.upload_id, plan.generation)
        except (OSError, StoreError) as exc:
            store.discard_tmp(staged.tmp)
            raise SwarmError(ErrorCode.dependency_unavailable) from exc
        row.verified_generation, row.verified_manifest_sha256 = plan.generation, finding.digest
        row.verified_at, row.state, row.error_code = func.now(), "verified", None
    else:
        if staged.tmp is not None:
            store.discard_tmp(staged.tmp)
        store.discard_frozen_before(row.upload_id, plan.generation)  # прежние копии относились к снятому свидетельству
        # Не хватает/лишнее/изменено: операция остаётся пригодной для докачки, но не verified.
        code = f"verify_{finding.code or 'digest_mismatch'}"
        row.state, row.error_code = "staging", code
        row.frozen_generation = row.frozen_at = None
    store.discard_frozen_before(row.upload_id, plan.generation)  # прежние поколения не опубликованы (иначе state=active)
    _touch(row)
    await session.flush()
    await session.refresh(row)
    return _outcome(row)


def _outcome(row: HarnessUploadOperation) -> Outcome:
    return Outcome(
        entity_type="harness_upload", entity_id=row.upload_id, revision=row.revision, operation_id=row.upload_id,
        result=status_view(row).model_dump(mode="json"),
    )


async def plan_activate(
    sessionmaker: async_sessionmaker[AsyncSession], *, owner_id: uuid.UUID, upload_id: uuid.UUID,
    expected_revision: str,
) -> ActivatePlan:
    """Короткая транзакция: fence по revision и проверка свидетельств verify. Поколение не меняется."""
    async with transaction(sessionmaker) as session:
        row = await _lock_chain(session, owner_id, upload_id)
        if row.state == "active":  # цель уже достигнута: текущее evidence (любой revision), без повторной публикации
            return ActivatePlan(owner_id, upload_id, row.generation, row.revision, row.workspace_revision_ref or "",
                                row.verified_manifest_sha256 or "", (), already_active=True)
        _fence_revision(row, expected_revision)
        if row.state != "verified":
            raise SwarmError(ErrorCode.state_conflict)
        try:
            guard.check_activation_evidence(
                manifest_sha256=row.manifest_sha256, verified_sha256=row.verified_manifest_sha256,
                generation=row.generation, frozen_generation=row.frozen_generation,
                verified_generation=row.verified_generation,
            )
        except GuardViolation as violation:
            raise error_from_guard(violation) from violation
        return ActivatePlan(
            owner_id, upload_id, row.generation, row.revision, guard.registry_ref(upload_id, row.verified_generation),
            row.manifest_sha256, _entries_of(row),
        )


async def demote_unverified(sessionmaker: async_sessionmaker[AsyncSession], plan: ActivatePlan, code: str) -> None:
    """Frozen-копия не прошла повторную проверку: verified аннулируется, нужен новый verify."""
    async with transaction(sessionmaker) as session:
        row = await _lock_chain(session, plan.owner_id, plan.upload_id)
        if (row.state, row.generation, row.revision) == ("verified", plan.generation, plan.revision):
            row.state, row.error_code = "staging", code
            row.verified_generation = row.verified_manifest_sha256 = row.verified_at = None
            row.frozen_generation = row.frozen_at = None
            _touch(row)


class PublishRefused(SwarmError):
    """Свидетельства на диске не совпали: это состояние операции, а не сбой инфраструктуры."""

    def __init__(self, reason: str) -> None:
        super().__init__(ErrorCode.state_conflict)
        self.reason = reason


def prepare_publish(store: WorkspaceStore, plan: ActivatePlan) -> str:
    """Файловая часть activate (вне транзакции БД): перечитать frozen/published и записать marker."""
    try:
        return store.prepare_publish(plan.ref, plan.upload_id, plan.generation, plan.digest, plan.entries)
    except StoreError as exc:
        if str(exc) in ("frozen_changed", "marker_other", "published_bytes", "published_without_marker"):
            raise PublishRefused(str(exc)) from exc
        raise SwarmError(ErrorCode.dependency_unavailable) from exc
    except OSError as exc:
        raise SwarmError(ErrorCode.dependency_unavailable) from exc


async def complete_activate(session: AsyncSession, store: WorkspaceStore, *, plan: ActivatePlan) -> Outcome:
    """Обработчик C0-команды activate: под блокировкой строки один rename + запись ревизии и active."""
    row = await _lock_chain(session, plan.owner_id, plan.upload_id)
    if row.state == "active":
        if plan.already_active or row.workspace_revision_ref == plan.ref:
            return _outcome(row)  # конкурент/повтор достиг той же цели: то же evidence, без второй публикации
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(row.revision))
    if plan.already_active or (row.state, row.generation, row.revision) != ("verified", plan.generation, plan.revision):
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(row.revision))
    try:
        marker = store.finalize_publish(plan.ref, plan.upload_id, plan.generation, plan.digest)
    except StoreError as exc:
        raise SwarmError(ErrorCode.dependency_unavailable) from exc
    except OSError as exc:
        raise SwarmError(ErrorCode.dependency_unavailable) from exc
    now = await _db_now(session)
    session.add(HarnessWorkspaceRevision(
        revision_id=uuid.uuid4(), revision_ref=plan.ref, owner_id=row.owner_id, node_id=row.node_id,
        upload_id=row.upload_id, verified_generation=row.verified_generation, staging_id=row.staging_id,
        manifest=row.manifest, manifest_format=row.manifest_format, manifest_sha256=row.manifest_sha256,
        verified_manifest_sha256=row.verified_manifest_sha256, files_count=row.files_count,
        total_bytes=row.total_bytes, published_marker=marker, published_at=now,
    ))
    await session.flush()  # ревизия существует раньше, чем на неё сошлётся строка операции (FK)
    row.published_marker, row.published_at = marker, now
    row.workspace_revision_ref, row.state, row.error_code = plan.ref, "active", None
    _touch(row)
    await session.flush()
    await session.refresh(row)
    return _outcome(row)


async def reconcile(
    sessionmaker: async_sessionmaker[AsyncSession], store: WorkspaceStore, *, owner_id: uuid.UUID,
    upload_id: uuid.UUID,
) -> str:
    """Сверка после сбоя: marker + digest + строка. Возвращает исход, ничего не публикуя повторно.

    `active` — всё сошлось; `completed` — публикация была на диске, а строки нет: строка достроена;
    `pending` — marker-намерение без каталога или нет следов: activate можно повторить; `abandoned` — брошенный
    verifying возвращён в staging; `unknown` — следы расходятся, состояние не меняется (нужен человек).
    """
    async with transaction(sessionmaker) as session:
        row = await _lock_chain(session, owner_id, upload_id)
        now = await _db_now(session)
        if row.state == "verifying":
            if row.frozen_at is not None and now - row.frozen_at < VERIFY_LEASE:
                return "pending"
            row.state, row.error_code = "staging", "verify_abandoned"
            row.frozen_generation = row.frozen_at = None
            _touch(row)
            return "abandoned"
        if row.state == "active":
            if row.workspace_revision_ref is not None and await retired_by(session, row.workspace_revision_ref) is not None:
                return "retired"  # cleanup снял ревизию намеренно: отсутствие каталога — не расхождение
            seen = await asyncio.to_thread(
                store.inspect_published, row.workspace_revision_ref, row.upload_id, row.verified_generation,
                row.verified_manifest_sha256, _entries_of(row),
            )
            return "active" if seen == "published" else "unknown"
        if row.state != "verified" or row.verified_generation is None:
            return "pending"
        ref = guard.registry_ref(row.upload_id, row.verified_generation)
        seen = await asyncio.to_thread(
            store.inspect_published, ref, row.upload_id, row.verified_generation, row.manifest_sha256, _entries_of(row),
        )
        if seen == "conflict":
            return "unknown"
        if seen != "published":
            return "pending"
        plan = ActivatePlan(owner_id, upload_id, row.generation, row.revision, ref, row.manifest_sha256, ())
        await complete_activate(session, store, plan=plan)
        return "completed"


async def lock_active_revision(
    session: AsyncSession, *, owner_id: uuid.UUID, node_id: uuid.UUID, ref: str
) -> HarnessWorkspaceRevision:
    """Блокировка входа для Task.create/bind: upload (S) в транзакции вызывающего; revision только читается.

    Строка revision неизменяема (триггер) и у runtime нет UPDATE на неё, поэтому блокировать её нечем и незачем:
    удерживаемая upload (S) не даёт cleanup убрать вход.

    Порядок блокировок общий с cleanup (control → node → chat → upload → revision): пока транзакция
    держит эти блокировки, cleanup не может убрать опубликованный вход между проверкой и записью ссылки.
    Чужая/неизвестная ссылка — not_found; не активная, чужой узел, расхождение digest/маркера — state_conflict.
    """
    parsed = guard.parse_registry_ref(ref)
    if parsed is None:
        raise SwarmError(ErrorCode.not_found)
    upload = await session.scalar(
        select(HarnessUploadOperation)
        .where(HarnessUploadOperation.upload_id == parsed[0], HarnessUploadOperation.owner_id == owner_id)
        .with_for_update(read=True).execution_options(populate_existing=True)
    )
    if upload is None:
        raise SwarmError(ErrorCode.not_found)
    if upload.state != "active" or upload.workspace_revision_ref != ref or upload.node_id != node_id:
        raise SwarmError(ErrorCode.state_conflict)
    revision = await session.scalar(
        select(HarnessWorkspaceRevision)
        .where(HarnessWorkspaceRevision.revision_ref == ref, HarnessWorkspaceRevision.owner_id == owner_id)
        .execution_options(populate_existing=True)
    )
    if revision is None:
        raise SwarmError(ErrorCode.not_found)
    # Снятая cleanup ревизия больше не вход: проверка после блокировки upload (S), поэтому видит уже зафиксированное снятие.
    if await session.scalar(select(HarnessRevisionRetirement.revision_ref).where(
            HarnessRevisionRetirement.revision_ref == ref)) is not None:
        raise SwarmError(ErrorCode.state_conflict)
    if (revision.node_id, revision.upload_id) != (node_id, upload.upload_id) or (
        revision.verified_manifest_sha256 != revision.manifest_sha256
    ):
        raise SwarmError(ErrorCode.state_conflict)
    return revision


# --- stage09: cleanup (preview/execute) -------------------------------------------------------------------------------
# Только БД-часть. Файлы и отпечатки — у исполнителя операций; здесь — какие строки вообще могут быть кандидатами и
# блокировка/снятие под замком upload (X, NOWAIT): параллельный Task.create держит upload (S), поэтому один из двоих получает конфликт.

CLEANUP_UPLOAD_STATES = ("active", "failed", "expired")
OPEN_UPLOAD_STATES = ("registered", "staging", "verified")


@dataclass(frozen=True)
class CleanupCandidate:
    """Кандидат по данным БД (без файловой проверки). `upload_id` — владелец замка."""

    kind: str  # staging | frozen | revision | retired_revision
    ref: str
    path: str
    upload_id: uuid.UUID


@dataclass(frozen=True)
class CleanupData:
    candidates: dict[tuple[str, str], CleanupCandidate]
    uploads: dict[uuid.UUID, tuple[str, int | None, bool]]  # upload_id -> (state, frozen_generation, expired)


async def cleanup_candidates(
    session: AsyncSession, *, owner_id: uuid.UUID, node_id: uuid.UUID, keep: int, pinned: set[str],
) -> CleanupData:
    """Что по БД МОЖНО убрать: терминальные/просроченные staging, устаревшие frozen, неиспользуемые и уже снятые ревизии.

    Сохраняются: незавершённый verify (`verifying`, непросроченные registered/staging/verified), актуальное поколение frozen,
    `keep` новейших ревизий узла и ревизии из `pinned` (незавершённые задачи/операции). Чужие и неизвестные ссылки не появляются."""
    now = await _db_now(session)
    uploads = (await session.execute(
        select(
            HarnessUploadOperation.upload_id, HarnessUploadOperation.state, HarnessUploadOperation.staging_id,
            HarnessUploadOperation.staging_locator, HarnessUploadOperation.frozen_generation,
            HarnessUploadOperation.expires_at,
        ).where(HarnessUploadOperation.owner_id == owner_id, HarnessUploadOperation.node_id == node_id)
    )).all()
    found: dict[tuple[str, str], CleanupCandidate] = {}
    for up in uploads:
        expired = up.expires_at is not None and up.expires_at <= now
        if up.state in CLEANUP_UPLOAD_STATES or (expired and up.state in OPEN_UPLOAD_STATES):
            found[("staging", up.staging_id)] = CleanupCandidate(
                "staging", up.staging_id, f"staging/{up.staging_locator}", up.upload_id)
    # frozen: имена поколений ищет исполнитель; здесь решается, какие поколения устарели (generation < актуального или нет свидетельства)
    current = {u.upload_id: (u.state, u.frozen_generation, bool(u.expires_at is not None and u.expires_at <= now)) for u in uploads}
    revisions = (await session.execute(
        select(HarnessWorkspaceRevision.revision_ref, HarnessWorkspaceRevision.upload_id, HarnessWorkspaceRevision.published_at)
        .where(HarnessWorkspaceRevision.owner_id == owner_id, HarnessWorkspaceRevision.node_id == node_id)
        .order_by(HarnessWorkspaceRevision.published_at.desc(), HarnessWorkspaceRevision.revision_ref)
    )).all()
    retired = set((await session.scalars(select(HarnessRevisionRetirement.revision_ref).where(
        HarnessRevisionRetirement.owner_id == owner_id, HarnessRevisionRetirement.node_id == node_id))).all())
    fresh = 0
    for rev in revisions:
        if rev.revision_ref in retired:
            found[("retired_revision", rev.revision_ref)] = CleanupCandidate(
                "retired_revision", rev.revision_ref, f"published/{rev.revision_ref}", rev.upload_id)
            continue
        fresh += 1
        if fresh > keep and rev.revision_ref not in pinned:
            found[("revision", rev.revision_ref)] = CleanupCandidate(
                "revision", rev.revision_ref, f"published/{rev.revision_ref}", rev.upload_id)
    return CleanupData(found, current)


def frozen_is_stale(upload_state: str | None, frozen_generation: int | None, expired: bool, generation: int) -> bool:
    """Устарело ли поколение frozen. `verifying` (незавершённый verify) и актуальное поколение `verified` сохраняются."""
    if upload_state is None:
        return False  # чужая/неизвестная копия — не кандидат
    if upload_state == "verifying":
        return frozen_generation is not None and generation < frozen_generation
    if upload_state in CLEANUP_UPLOAD_STATES or expired:
        return True
    if upload_state == "verified":
        return frozen_generation is None or generation != frozen_generation
    return True  # registered/staging: свидетельства verify нет, любое поколение лишнее


async def lock_upload_for_cleanup(session: AsyncSession, *, owner_id: uuid.UUID, upload_id: uuid.UUID) -> str:
    """upload (X, NOWAIT). `ok`; `locked` — строку держит параллельная команда (Task.create/verify); `missing` — чужая/нет."""
    from sqlalchemy.exc import DBAPIError

    try:
        async with session.begin_nested():
            row = await session.scalar(
                select(HarnessUploadOperation.upload_id)
                .where(HarnessUploadOperation.upload_id == upload_id, HarnessUploadOperation.owner_id == owner_id)
                .with_for_update(nowait=True)
            )
    except DBAPIError as exc:
        origin = exc.orig
        if "55P03" in {getattr(origin, "sqlstate", None), getattr(origin, "pgcode", None)} or "lock" in str(origin).lower():
            return "locked"  # LockNotAvailable
        raise
    return "ok" if row is not None else "missing"


async def retire_revision(
    session: AsyncSession, *, owner_id: uuid.UUID, node_id: uuid.UUID, ref: str, operation_id: uuid.UUID
) -> None:
    """Навсегда снимает ревизию с использования (вызывать под `lock_upload_for_cleanup`). Повтор тем же — без эффекта."""
    await session.execute(
        pg_insert(HarnessRevisionRetirement)
        .values(revision_ref=ref, owner_id=owner_id, node_id=node_id, operation_id=operation_id)
        .on_conflict_do_nothing(index_elements=[HarnessRevisionRetirement.revision_ref])
    )


async def retired_by(session: AsyncSession, ref: str) -> uuid.UUID | None:
    return await session.scalar(select(HarnessRevisionRetirement.operation_id).where(
        HarnessRevisionRetirement.revision_ref == ref))


async def latest_active_revision(session: AsyncSession, *, owner_id: uuid.UUID, node_id: uuid.UUID) -> HarnessWorkspaceRevision:
    """Новейшая не снятая ревизия узла владельца (вход проверочных пресетов по умолчанию). Нет — not_found."""
    row = await session.scalar(
        select(HarnessWorkspaceRevision)
        .where(HarnessWorkspaceRevision.owner_id == owner_id, HarnessWorkspaceRevision.node_id == node_id,
               HarnessWorkspaceRevision.revision_ref.not_in(select(HarnessRevisionRetirement.revision_ref)))
        .order_by(HarnessWorkspaceRevision.published_at.desc()).limit(1)
    )
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return row
