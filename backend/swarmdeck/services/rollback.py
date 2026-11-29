"""C21: локальные rollback points и честные, идемпотентные revert receipts."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import stat
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from pydantic import ValidationError
from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards.base import GuardViolation
from dontdo.guards.rollback import (
    assert_allowed_paths,
    assert_free_space,
    assert_honest_receipt,
    assert_snapshot_path,
)
from swarmdeck.core.models.artifacts import ArtifactTaskRow
from swarmdeck.core.models.core import AgentRun, ExternalOperation, Task
from swarmdeck.core.models.journal import RevertReceipt, RollbackPoint, SessionRun
from swarmdeck.services import approvals, events
from swarmdeck.wire import c21_rollback as dto
from swarmdeck.wire.c05_approval import ApprovalKind
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard, error_from_validation
from swarmdeck.wire.types import format_time, int_to_rev


@dataclass(frozen=True)
class RollbackContext:
    point_id: uuid.UUID
    workspace_root: Path | None
    snapshot_root: Path | None
    paths: tuple[str, ...]
    allowlist: tuple[str, ...]
    scope: str = "task"
    task_id: uuid.UUID | None = None
    run_id: uuid.UUID | None = None


@dataclass(frozen=True)
class DomainCapture:
    manifest: dict[str, Any]
    bytes: int = 0
    inodes: int = 0
    file_snapshot_ref: str | None = None
    verified: bool = True


@dataclass(frozen=True)
class DomainRevert:
    reverted: bool
    skipped_reason: str | None = None


class RevertDomainHandler(Protocol):
    async def capture(
        self, session: AsyncSession, context: RollbackContext
    ) -> DomainCapture: ...

    async def revert(
        self, session: AsyncSession, context: RollbackContext, manifest: dict[str, Any]
    ) -> DomainRevert: ...


def _unlink_if_present(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _guard(check, **kwargs: Any) -> Any:
    try:
        return check(**kwargs)
    except GuardViolation as violation:
        raise error_from_guard(violation) from violation


def _uuid(value: uuid.UUID | str | None) -> uuid.UUID | None:
    if value is None or isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(value)
    except (ValueError, TypeError, AttributeError) as exc:
        raise SwarmError(ErrorCode.validation_error) from exc


def _positive_or_zero_revision(value: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise SwarmError(ErrorCode.validation_error) from exc
    if parsed < 0 or str(parsed) != value:
        raise SwarmError(ErrorCode.validation_error)
    return parsed


def revert_approval_target(
    revert_id: uuid.UUID,
    rollback_point_id: uuid.UUID,
    expected_revision: str,
    *,
    mode: str = "safe",
) -> approvals.ActionTarget:
    """Строит C05 target, привязанный к точке, revision, режиму и revert ID."""
    try:
        request = dto.RevertRequestDTO(
            revert_id=str(revert_id),
            rollback_point_id=str(rollback_point_id),
            expected_revision=expected_revision,
            mode=mode,
        )
    except ValidationError as exc:
        raise error_from_validation(exc) from exc
    revision = _positive_or_zero_revision(request.expected_revision)
    kind = ApprovalKind.revert
    payload = {"mode": request.mode, "revert_id": request.revert_id}
    return approvals.ActionTarget(
        action_kind=kind,
        target_id=rollback_point_id,
        target_revision=revision,
        payload_hash=approvals.hash_action(kind, rollback_point_id, revision, payload),
    )


def _point_dto(row: RollbackPoint) -> dto.RollbackPointDTO:
    try:
        return dto.RollbackPointDTO(
            rollback_point_id=str(row.rollback_point_id),
            revision=int_to_rev(row.revision),
            scope=row.scope,
            reason=row.reason,
            trigger=row.trigger,
            trigger_operation_id=(
                str(row.trigger_operation_id) if row.trigger_operation_id else None
            ),
            task_id=str(row.task_id) if row.task_id else None,
            run_id=str(row.run_id) if row.run_id else None,
            release_id=str(row.release_id) if row.release_id else None,
            consistency_epoch=int_to_rev(row.consistency_epoch),
            state=row.state,
            domains=list(row.domains),
            manifest_artifact_id=(
                str(row.manifest_artifact_id) if row.manifest_artifact_id else None
            ),
            db_watermark=int_to_rev(row.db_watermark) if row.db_watermark is not None else None,
            file_snapshot_ref=row.file_snapshot_ref,
            bytes=row.bytes,
            inodes=row.inodes,
            expires_at=format_time(row.expires_at) if row.expires_at else None,
            captured_at=format_time(row.captured_at),
            consumed_by_revert_id=(
                str(row.consumed_by_revert_id) if row.consumed_by_revert_id else None
            ),
            expected_revision=int_to_rev(row.target_revision),
        )
    except ValidationError as exc:
        raise error_from_validation(exc) from exc


def _receipt_dto(row: RevertReceipt) -> dto.RevertReceiptDTO:
    try:
        return dto.RevertReceiptDTO(
            revert_id=str(row.revert_id),
            rollback_point_id=str(row.rollback_point_id),
            state=row.state,
            reverted_domains=list(row.reverted_domains),
            skipped_domains=row.skipped_domains,
            unreverted_effect_ids=[str(value) for value in row.unreverted_effect_ids],
            new_epoch=int_to_rev(row.new_epoch) if row.new_epoch is not None else None,
            resumed_state=row.resumed_state,
            operation_id=str(row.operation_id) if row.operation_id else None,
            created_at=format_time(row.created_at),
        )
    except ValidationError as exc:
        raise error_from_validation(exc) from exc


def _guarded_paths(root: Path, paths: tuple[str, ...], allowlist: tuple[str, ...]) -> tuple[str, ...]:
    return _guard(assert_allowed_paths, root=root, paths=paths, allowlist=allowlist)


def _check_capacity(path: Path, required_bytes: int, required_inodes: int) -> None:
    _guard(
        assert_free_space,
        path=path,
        required_bytes=required_bytes,
        required_inodes=required_inodes,
    )


FILE_SNAPSHOT_LIMIT = 64 * 1024 * 1024  # снимок читается в память: предел на файл и на всю точку
TOTAL_SNAPSHOT_LIMIT = 256 * 1024 * 1024
DB_ROWS_TABLE_ALLOWLIST = frozenset({"artifact_tasks"})


class FilesDomainHandler:
    async def capture(self, session: AsyncSession, context: RollbackContext) -> DomainCapture:
        del session
        return await asyncio.to_thread(self._capture_sync, context)

    @staticmethod
    def _capture_sync(context: RollbackContext) -> DomainCapture:
        root = context.workspace_root
        snapshot_root = context.snapshot_root
        if root is None or snapshot_root is None:
            raise OSError("scope unavailable")
        paths = _guarded_paths(root, context.paths, context.allowlist)
        _guard(assert_snapshot_path, path=snapshot_root, kind="directory")

        sources: list[tuple[str, bytes | None, int, str | None, int]] = []
        required_bytes = 0
        existing_count = 0
        for index, relative in enumerate(paths):
            source = root / relative
            try:
                fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)  # ссылка вместо файла — отказ, а не чтение чужого
            except FileNotFoundError:
                sources.append((relative, None, index, None, 0))
                continue
            except OSError as exc:
                raise OSError("non-regular file") from exc
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):  # до fdopen: для каталога он падает, а дескриптор остался бы открытым
                    raise OSError("non-regular file")
            except BaseException:
                os.close(fd)
                raise
            with os.fdopen(fd, "rb") as handle:
                before = os.fstat(handle.fileno())  # проверка и чтение — по одному дескриптору, подмена по имени не страшна
                if before.st_size > FILE_SNAPSHOT_LIMIT or required_bytes + before.st_size > TOTAL_SNAPSHOT_LIMIT:
                    raise OSError("snapshot too large")
                data = handle.read(FILE_SNAPSHOT_LIMIT + 1)
                after = os.fstat(handle.fileno())
            if len(data) > FILE_SNAPSHOT_LIMIT or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise OSError("file changed during capture")
            digest = hashlib.sha256(data).hexdigest()
            sources.append((relative, data, index, digest, stat.S_IMODE(before.st_mode)))
            required_bytes += len(data)
            existing_count += 1

        _check_capacity(snapshot_root, required_bytes, existing_count + 1)
        snapshot_dir = snapshot_root / str(context.point_id)
        if snapshot_dir.exists() or snapshot_dir.is_symlink():
            raise OSError("snapshot already exists")
        snapshot_dir.mkdir(mode=0o700)
        _guard(assert_snapshot_path, path=snapshot_dir, kind="directory")
        entries: list[dict[str, Any]] = []
        try:
            for relative, data, index, digest, mode in sources:
                if data is None:
                    entries.append({"path": relative, "exists": False})
                    continue
                key = f"file-{index:06d}"
                target = snapshot_dir / key
                with target.open("xb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                target.chmod(0o600)
                saved = target.read_bytes()
                if hashlib.sha256(saved).hexdigest() != digest or len(saved) != len(data):
                    raise OSError("snapshot verification failed")
                entries.append(
                    {
                        "path": relative,
                        "exists": True,
                        "key": key,
                        "digest": "sha256:" + digest,
                        "bytes": len(data),
                        "mode": mode,
                    }
                )
        except Exception:
            shutil.rmtree(snapshot_dir, ignore_errors=True)
            raise
        return DomainCapture(
            manifest={"entries": entries},
            bytes=required_bytes,
            inodes=existing_count + 1,
            file_snapshot_ref=f"snap://{context.point_id}",
        )

    async def revert(
        self, session: AsyncSession, context: RollbackContext, manifest: dict[str, Any]
    ) -> DomainRevert:
        del session
        root = context.workspace_root
        snapshot_root = context.snapshot_root
        if root is None or snapshot_root is None:
            return DomainRevert(False, "scope_unavailable")
        entries = manifest.get("entries")
        if not isinstance(entries, list):
            return DomainRevert(False, "manifest_invalid")
        recorded_paths = tuple(
            item.get("path") for item in entries if isinstance(item, dict) and isinstance(item.get("path"), str)
        )
        try:
            _guarded_paths(root, recorded_paths, context.allowlist)
        except SwarmError:
            return DomainRevert(False, "outside_allowlist")
        if len(recorded_paths) != len(entries):
            return DomainRevert(False, "manifest_invalid")

        snapshot_dir = snapshot_root / str(context.point_id)
        try:
            _guard(assert_snapshot_path, path=snapshot_root, kind="directory")
            _guard(assert_snapshot_path, path=snapshot_dir, kind="directory")
        except SwarmError:
            return DomainRevert(False, "snapshot_unsafe")
        to_restore: list[tuple[dict[str, Any], Path, bytes | None]] = []
        required_bytes = 0
        for item in entries:
            if item.get("exists") is False:
                to_restore.append((item, root / item["path"], None))
                continue
            key = item.get("key")
            expected_digest = item.get("digest")
            expected_bytes = item.get("bytes")
            if (
                not isinstance(key, str)
                or re.fullmatch(r"file-[0-9]{6}", key) is None
                or not isinstance(expected_digest, str)
                or not isinstance(expected_bytes, int)
                or expected_bytes < 0
            ):
                return DomainRevert(False, "manifest_invalid")
            saved_path = snapshot_dir / key
            try:
                _guard(assert_snapshot_path, path=saved_path, kind="file")
                data = saved_path.read_bytes()
            except (OSError, SwarmError):
                return DomainRevert(False, "snapshot_missing")
            if (
                len(data) != expected_bytes
                or "sha256:" + hashlib.sha256(data).hexdigest() != expected_digest
            ):
                return DomainRevert(False, "snapshot_digest_mismatch")
            to_restore.append((item, root / item["path"], data))
            required_bytes += len(data)

        try:
            _check_capacity(root, required_bytes, 1 if required_bytes else 0)
        except SwarmError:
            return DomainRevert(False, "insufficient_space")

        try:
            for item, target, data in to_restore:
                _guarded_paths(root, (item["path"],), context.allowlist)
                if data is None:
                    try:
                        info = target.lstat()
                    except FileNotFoundError:
                        continue
                    if not stat.S_ISREG(info.st_mode):
                        return DomainRevert(False, "path_unsafe")
                    target.unlink()
                    continue

                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists() and (target.is_symlink() or not target.is_file()):
                    return DomainRevert(False, "path_unsafe")
                fd, temp_name = tempfile.mkstemp(prefix=".swarmdeck-restore-", dir=target.parent)
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(data)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.chmod(temp_name, int(item.get("mode", 0o600)) & 0o777)
                    os.replace(temp_name, target)
                finally:
                    _unlink_if_present(temp_name)
        except (OSError, SwarmError, GuardViolation):
            return DomainRevert(False, "apply_failed")
        return DomainRevert(True)


class DbRowsDomainHandler:
    """Snapshots only task-owned artifact links; append-only and secret tables are excluded."""

    async def capture(self, session: AsyncSession, context: RollbackContext) -> DomainCapture:
        if "artifact_tasks" not in DB_ROWS_TABLE_ALLOWLIST:
            raise ValueError("db_rows table is not allowlisted")
        if context.scope != "task" or context.task_id is None:
            raise ValueError("db_rows requires task scope")
        rows = (
            await session.execute(
                select(ArtifactTaskRow)
                .where(ArtifactTaskRow.task_id == context.task_id)
                .order_by(ArtifactTaskRow.artifact_id)
            )
        ).scalars().all()
        manifest_rows = [
            {
                "artifact_id": str(row.artifact_id),
                "task_id": str(row.task_id),
                "created_at": format_time(row.created_at),
            }
            for row in rows
        ]
        size = len(dto.DomainManifest(domain="db_rows", data={"rows": manifest_rows}).model_dump_json())
        if size > TOTAL_SNAPSHOT_LIMIT:
            raise SwarmError(ErrorCode.resource_wait)
        return DomainCapture({"version": 1, "table": "artifact_tasks", "rows": manifest_rows}, bytes=size)

    async def preview(
        self, session: AsyncSession, context: RollbackContext, manifest: dict[str, Any]
    ) -> dict[str, Any]:
        if "artifact_tasks" not in DB_ROWS_TABLE_ALLOWLIST:
            raise ValueError("db_rows table is not allowlisted")
        expected = self._rows(context, manifest)
        current = await self._current_rows(session, context)
        return {
            "table": "artifact_tasks",
            "snapshot_rows": len(expected),
            "current_rows": len(current),
            "conflict": current != expected,
        }

    async def revert(
        self, session: AsyncSession, context: RollbackContext, manifest: dict[str, Any]
    ) -> DomainRevert:
        if "artifact_tasks" not in DB_ROWS_TABLE_ALLOWLIST:
            return DomainRevert(False, "table_not_allowlisted")
        expected = self._rows(context, manifest)
        current = await self._current_rows(session, context)
        if current != expected:
            return DomainRevert(False, "row_changed_after_point")
        # artifact_tasks is append-only for the runtime role; only an unchanged snapshot is safe.
        return DomainRevert(True)

    @staticmethod
    def _rows(context: RollbackContext, manifest: dict[str, Any]) -> list[dict[str, str]]:
        if (
            context.scope != "task"
            or context.task_id is None
            or manifest.get("version") != 1
            or manifest.get("table") != "artifact_tasks"
            or not isinstance(manifest.get("rows"), list)
        ):
            raise ValueError("db_rows manifest invalid")
        rows: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in manifest["rows"]:
            if not isinstance(item, dict) or set(item) != {"artifact_id", "task_id", "created_at"}:
                raise ValueError("db_rows manifest invalid")
            try:
                artifact_id = str(uuid.UUID(item["artifact_id"]))
                task_id = str(uuid.UUID(item["task_id"]))
            except (TypeError, ValueError, AttributeError) as exc:
                raise ValueError("db_rows manifest invalid") from exc
            if task_id != str(context.task_id) or artifact_id in seen or not isinstance(item["created_at"], str):
                raise ValueError("db_rows manifest invalid")
            seen.add(artifact_id)
            rows.append({"artifact_id": artifact_id, "task_id": task_id, "created_at": item["created_at"]})
        return sorted(rows, key=lambda item: item["artifact_id"])

    @staticmethod
    async def _current_rows(
        session: AsyncSession, context: RollbackContext
    ) -> list[dict[str, str]]:
        if context.task_id is None:
            raise ValueError("db_rows requires task scope")
        statement = select(ArtifactTaskRow).where(ArtifactTaskRow.task_id == context.task_id)
        rows = (await session.execute(statement.order_by(ArtifactTaskRow.artifact_id))).scalars().all()
        return [
            {
                "artifact_id": str(row.artifact_id),
                "task_id": str(row.task_id),
                "created_at": format_time(row.created_at),
            }
            for row in rows
        ]


DOMAIN_HANDLERS: dict[str, RevertDomainHandler] = {
    "files": FilesDomainHandler(),
    "db_rows": DbRowsDomainHandler(),
}


def register_domain_handler(domain: str, handler: RevertDomainHandler) -> None:
    """Регистрирует обработчик C21 для DB/config/prompt и других доменов."""
    if not domain or domain == "files":
        raise ValueError("files — встроенный домен")
    DOMAIN_HANDLERS[domain] = handler


async def _emit(
    session: AsyncSession,
    *,
    event_type: str,
    entity_type: str,
    entity_id: uuid.UUID,
    revision: int,
    task_id: uuid.UUID | None,
    run_id: uuid.UUID | None,
    payload: dict[str, Any],
) -> None:
    await events.emit(
        session,
        events.DomainEvent(
            event_type=event_type,
            entity_type=entity_type,
            entity_id=entity_id,
            entity_revision=revision,
            correlation_id=uuid.uuid4(),
            task_id=task_id,
            run_id=run_id,
            payload=payload,
        ),
    )


async def _scope_rows(
    session: AsyncSession, request: dto.RollbackCaptureDTO
) -> tuple[uuid.UUID | None, uuid.UUID | None, uuid.UUID | None, int]:
    task_id = _uuid(request.task_id)
    run_id = _uuid(request.run_id)
    release_id = _uuid(request.release_id)
    target_revision = _positive_or_zero_revision(request.expected_revision)
    if request.scope in {"task", "run"}:
        if task_id is None:
            raise SwarmError(ErrorCode.validation_error)
        task = await session.get(Task, task_id)
        if task is None:
            raise SwarmError(ErrorCode.not_found)
        if task.revision != target_revision:
            raise SwarmError(ErrorCode.stale_revision)
    if request.scope == "run":
        if run_id is None:
            raise SwarmError(ErrorCode.validation_error)
        run = await session.get(AgentRun, run_id)
        if run is None or run.task_id != task_id:
            raise SwarmError(ErrorCode.not_found)
    if request.scope == "release" and release_id is None:
        raise SwarmError(ErrorCode.validation_error)
    if request.scope == "system" and any((task_id, run_id, release_id)):
        raise SwarmError(ErrorCode.validation_error)
    return task_id, run_id, release_id, target_revision


async def capture_rollback_point(
    session: AsyncSession,
    request: dto.RollbackCaptureDTO,
    *,
    workspace_root: Path | None = None,
    snapshot_root: Path | None = None,
    handlers: dict[str, RevertDomainHandler] | None = None,
) -> dto.RollbackPointDTO:
    """Снимает только запрошенные domains; file I/O выполняется до DB row lock/write."""
    if not isinstance(request, dto.RollbackCaptureDTO):
        try:
            request = dto.RollbackCaptureDTO.model_validate(request)
        except ValidationError as exc:
            raise error_from_validation(exc) from exc
    if not request.domains or len(request.domains) != len(set(request.domains)):
        raise SwarmError(ErrorCode.validation_error)
    if any(not domain or len(domain) > 40 for domain in request.domains):
        raise SwarmError(ErrorCode.validation_error)
    task_id, run_id, release_id, target_revision = await _scope_rows(session, request)
    point_id = uuid.uuid4()
    context = RollbackContext(
        point_id=point_id,
        workspace_root=workspace_root,
        snapshot_root=snapshot_root,
        paths=tuple(request.paths),
        allowlist=tuple(request.allowlist),
        scope=request.scope,
        task_id=task_id,
        run_id=run_id,
    )
    registry = handlers if handlers is not None else DOMAIN_HANDLERS
    manifest: dict[str, Any] = {}
    total_bytes = 0
    total_inodes = 0
    snapshot_ref: str | None = None
    state = "ready" if request.policy_enabled else "invalid"
    invalid_reason = None if request.policy_enabled else "policy_disabled"
    if request.policy_enabled:
        try:
            for domain in request.domains:
                handler = registry.get(domain)
                if handler is None:
                    manifest[domain] = {"handler_missing": True}
                    continue
                captured = await handler.capture(session, context)
                if not captured.verified:
                    raise OSError("capture verification failed")
                manifest[domain] = captured.manifest
                total_bytes += captured.bytes
                total_inodes += captured.inodes
                if captured.file_snapshot_ref:
                    snapshot_ref = captured.file_snapshot_ref
        except SwarmError as exc:
            if exc.code != ErrorCode.resource_wait:
                raise
            state = "invalid"
            invalid_reason = "insufficient_capacity"
        except (OSError, ValueError):
            state = "invalid"
            invalid_reason = "capture_failed"
        if state == "invalid" and snapshot_root is not None:
            shutil.rmtree(snapshot_root / str(point_id), ignore_errors=True)
            manifest = {"capture_error": invalid_reason}
            total_bytes = 0
            total_inodes = 0
            snapshot_ref = None

    row = RollbackPoint(
        rollback_point_id=point_id,
        revision=1,
        scope=request.scope,
        reason=request.reason,
        trigger=request.trigger,
        trigger_operation_id=_uuid(request.trigger_operation_id),
        task_id=task_id,
        run_id=run_id,
        release_id=release_id,
        consistency_epoch=_positive_or_zero_revision(request.consistency_epoch),
        target_revision=target_revision,
        state="capturing",
        domains=list(request.domains),
        manifest=manifest,
        file_snapshot_ref=snapshot_ref,
        bytes=total_bytes,
        inodes=total_inodes,
    )
    session.add(row)
    await session.flush()
    row.state = state
    await session.flush()
    if run_id is not None:
        run_session = (
            await session.execute(select(SessionRun).where(SessionRun.run_id == run_id))
        ).scalar_one_or_none()
        if run_session is not None:
            run_session.last_rollback_point_id = point_id
            run_session.retention_class = "pinned"
    await _emit(
        session,
        event_type="rollback.point_captured" if state == "ready" else "rollback.point_invalid",
        entity_type="rollback_point",
        entity_id=point_id,
        revision=row.revision,
        task_id=task_id,
        run_id=run_id,
        payload={"state": state, "domains": list(row.domains)},
    )
    return _point_dto(row)


async def _current_revision(session: AsyncSession, point: RollbackPoint) -> int:
    if point.task_id is None:
        return point.target_revision
    task = await session.get(Task, point.task_id)
    if task is None:
        raise SwarmError(ErrorCode.not_found)
    return task.revision


async def preview_rollback_point(
    session: AsyncSession,
    *,
    rollback_point_id: uuid.UUID,
    expected_revision: str,
    workspace_root: Path | None = None,
    snapshot_root: Path | None = None,
    allowlist: tuple[str, ...] = (),
    handlers: dict[str, RevertDomainHandler] | None = None,
) -> dict[str, Any]:
    """Read-only preview: it does not reserve a point, consume approval, or write audit/events."""
    point = await session.get(RollbackPoint, rollback_point_id)
    if point is None:
        raise SwarmError(ErrorCode.not_found)
    if point.state != "ready":
        raise SwarmError(ErrorCode.state_conflict)
    if (
        _positive_or_zero_revision(expected_revision) != point.target_revision
        or await _current_revision(session, point) != point.target_revision
    ):
        raise SwarmError(ErrorCode.stale_revision)
    context = RollbackContext(
        point_id=point.rollback_point_id,
        workspace_root=workspace_root,
        snapshot_root=snapshot_root,
        paths=tuple(allowlist),
        allowlist=tuple(allowlist),
        scope=point.scope,
        task_id=point.task_id,
        run_id=point.run_id,
    )
    registry = handlers if handlers is not None else DOMAIN_HANDLERS
    domains: list[dict[str, Any]] = []
    for domain in point.domains:
        handler = registry.get(domain)
        preview = getattr(handler, "preview", None) if handler is not None else None
        if not callable(preview) or point.manifest.get(domain, {}).get("handler_missing"):
            domains.append({"domain": domain, "available": False, "reason": "preview_unavailable"})
            continue
        try:
            result = await preview(session, context, point.manifest.get(domain, {}))
        except (OSError, ValueError, GuardViolation, SwarmError):
            domains.append({"domain": domain, "available": True, "conflict": True, "reason": "manifest_invalid"})
            continue
        domains.append({"domain": domain, "available": True, **result})
    return {"rollback_point_id": str(point.rollback_point_id), "state": point.state, "domains": domains}


async def _unreverted_effects(session: AsyncSession, point: RollbackPoint) -> list[uuid.UUID]:
    conditions = []
    if point.task_id is not None:
        conditions.append(ExternalOperation.task_id == point.task_id)
    if point.run_id is not None:
        conditions.append(ExternalOperation.origin_run_id == point.run_id)
    if not conditions:
        return []
    rows = (
        await session.execute(
            select(ExternalOperation.operation_id)
            .where(
                or_(*conditions),
                ExternalOperation.safety != "read_only",
            )
            .order_by(ExternalOperation.operation_id)
        )
    ).scalars()
    return list(rows)


async def revert_rollback_point(
    session: AsyncSession,
    *,
    revert_id: uuid.UUID,
    rollback_point_id: uuid.UUID,
    expected_revision: str,
    workspace_root: Path | None = None,
    snapshot_root: Path | None = None,
    allowlist: tuple[str, ...] = (),
    owner_action: bool = True,
    owner_id: uuid.UUID | None = None,
    approval_id: uuid.UUID | None = None,
    mode: str = "safe",
    handlers: dict[str, RevertDomainHandler] | None = None,
) -> dto.RevertReceiptDTO:
    """Применяет safe-revert в области point; commit остаётся за вызывающим кодом."""
    request = dto.RevertRequestDTO(
        revert_id=str(revert_id),
        rollback_point_id=str(rollback_point_id),
        expected_revision=expected_revision,
        mode=mode,
    )
    existing = await session.get(RevertReceipt, revert_id)
    expected = _positive_or_zero_revision(request.expected_revision)
    if existing is not None:
        if (
            existing.rollback_point_id != rollback_point_id
            or existing.expected_revision != expected
        ):
            raise SwarmError(ErrorCode.idempotency_conflict)
        return _receipt_dto(existing)

    # строка точки блокируется до применения доменов: два отката с разными revert_id не могут оба «израсходовать» одну точку
    point = (
        await session.execute(
            select(RollbackPoint)
            .where(RollbackPoint.rollback_point_id == rollback_point_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if point is None:
        raise SwarmError(ErrorCode.not_found)
    if point.state != "ready":
        raise SwarmError(ErrorCode.state_conflict)
    if point.consumed_by_revert_id not in (None, revert_id):
        raise SwarmError(ErrorCode.state_conflict)
    if not owner_action:
        raise SwarmError(ErrorCode.forbidden)
    if request.mode == "full":
        raise SwarmError(ErrorCode.unsupported_feature)
    if expected != point.target_revision or await _current_revision(session, point) != point.target_revision:
        raise SwarmError(ErrorCode.stale_revision)
    if point.scope in {"release", "system"}:
        if owner_id is None or approval_id is None:
            raise SwarmError(ErrorCode.approval_required)
        await approvals.consume(
            session,
            owner_id=owner_id,
            approval_id=approval_id,
            target=revert_approval_target(
                revert_id,
                rollback_point_id,
                request.expected_revision,
                mode=request.mode,
            ),
            operation_id=revert_id,
        )

    context = RollbackContext(
        point_id=point.rollback_point_id,
        workspace_root=workspace_root,
        snapshot_root=snapshot_root,
        paths=tuple(allowlist),
        allowlist=tuple(allowlist),
        scope=point.scope,
        task_id=point.task_id,
        run_id=point.run_id,
    )
    registry = handlers if handlers is not None else DOMAIN_HANDLERS
    reverted: list[str] = []
    skipped: list[dict[str, str]] = []
    final_state = "partial"
    for domain in point.domains:
        handler = registry.get(domain)
        if handler is None or point.manifest.get(domain, {}).get("handler_missing"):
            skipped.append({"domain": domain, "reason": "handler_unavailable"})
            continue
        try:
            result = await handler.revert(session, context, point.manifest.get(domain, {}))
        except (OSError, ValueError, GuardViolation, SwarmError):
            skipped.append({"domain": domain, "reason": "apply_failed"})
            continue
        except Exception:
            skipped.append({"domain": domain, "reason": "unknown_result"})
            final_state = "unknown"
            break
        if result.reverted:
            reverted.append(domain)
        else:
            skipped.append({"domain": domain, "reason": result.skipped_reason or "not_reverted"})

    unreverted = await _unreverted_effects(session, point)
    if final_state != "unknown":
        final_state = "partial" if skipped or unreverted else "reverted"
    _guard(
        assert_honest_receipt,
        state=final_state,
        skipped_domains=skipped,
        unreverted_effect_ids=unreverted,
    )
    inserted = await session.execute(
        pg_insert(RevertReceipt)
        .values(
            revert_id=revert_id,
            rollback_point_id=point.rollback_point_id,
            expected_revision=expected,
            mode=request.mode,
            state=final_state,
            reverted_domains=reverted,
            skipped_domains=skipped,
            unreverted_effect_ids=unreverted,
            new_epoch=None,
            resumed_state="paused",
        )
        .on_conflict_do_nothing(index_elements=[RevertReceipt.revert_id])
        .returning(RevertReceipt.revert_id)
    )
    inserted_id = inserted.scalar_one_or_none()
    if inserted_id is None:
        duplicate = await session.get(RevertReceipt, revert_id)
        if duplicate is None:
            raise SwarmError(ErrorCode.authority_unavailable)
        if duplicate.rollback_point_id != rollback_point_id or duplicate.expected_revision != expected:
            raise SwarmError(ErrorCode.idempotency_conflict)
        return _receipt_dto(duplicate)

    point.consumed_by_revert_id = revert_id
    await session.flush()
    receipt = await session.get(RevertReceipt, revert_id, populate_existing=True)
    assert receipt is not None
    await _emit(
        session,
        event_type="rollback.reverted",
        entity_type="revert_receipt",
        entity_id=revert_id,
        revision=1,
        task_id=point.task_id,
        run_id=point.run_id,
        payload={
            "point_id": str(point.rollback_point_id),
            "state": final_state,
            "reverted_domains": reverted,
            "skipped_count": len(skipped),
            "unreverted_effect_count": len(unreverted),
            "resumed_state": "paused",
        },
    )
    return _receipt_dto(receipt)


async def list_rollback_points(
    session: AsyncSession, *, task_id: uuid.UUID | None = None, limit: int = 50
) -> list[dto.RollbackPointDTO]:
    """Точки возврата для владельца: новые сверху; секретов и содержимого файлов в них нет (только манифест и ссылки)."""
    stmt = select(RollbackPoint).order_by(RollbackPoint.captured_at.desc(), RollbackPoint.rollback_point_id).limit(max(1, min(limit, 200)))
    if task_id is not None:
        stmt = stmt.where(RollbackPoint.task_id == task_id)
    return [_point_dto(row) for row in await session.scalars(stmt)]


async def get_revert_receipt(
    session: AsyncSession, revert_id: uuid.UUID
) -> dto.RevertReceiptDTO | None:
    row = await session.get(RevertReceipt, revert_id)
    return _receipt_dto(row) if row is not None else None
