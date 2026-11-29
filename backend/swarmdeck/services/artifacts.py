"""C17: запись, изоляция, закрепление и проверяемое чтение артефактов."""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
import uuid
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO

from sqlalchemy import delete, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards import space
from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import assert_no_secrets
from swarmdeck.core.models.artifacts import ArtifactPinRow, ArtifactRow, ArtifactTaskRow
from swarmdeck.services import events
from swarmdeck.wire.c08_outbox import EntityType, EventType
from swarmdeck.wire.c17_artifacts import (
    Artifact,
    ArtifactClassification,
    ArtifactState,
    PinKind,
    RetentionPin,
)
from swarmdeck.wire.canonical import strict_json_loads
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard
from swarmdeck.wire.types import format_time

MAX_ARTIFACT_BYTES = 20 * 1024 * 1024
MEDIA_TYPES = frozenset(
    {
        "application/json",
        "application/octet-stream",
        "application/pdf",
        "image/jpeg",
        "image/png",
        "image/svg+xml",
        "text/html",
        "text/markdown",
        "text/plain",
    }
)
_CHUNK_SIZE = 64 * 1024


def _as_uuid(value: uuid.UUID | str) -> uuid.UUID:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(value)
    except (ValueError, TypeError, AttributeError) as exc:
        raise SwarmError(ErrorCode.validation_error) from exc


def _classification(value: ArtifactClassification | str) -> ArtifactClassification:
    try:
        return ArtifactClassification(value)
    except ValueError as exc:
        raise SwarmError(ErrorCode.validation_error) from exc


def _pin_kind(value: PinKind | str) -> PinKind:
    try:
        return PinKind(value)
    except ValueError as exc:
        raise SwarmError(ErrorCode.validation_error) from exc


def _checked_metadata(media_type: str, classification: ArtifactClassification) -> None:
    if not isinstance(media_type, str) or media_type not in MEDIA_TYPES:
        raise SwarmError(ErrorCode.validation_error)
    try:
        assert_no_secrets({"mime_type": media_type, "classification": classification.value}, rule="B7")
    except GuardViolation as violation:
        raise error_from_guard(violation) from None


class ArtifactStorage:
    """Хранилище адресных blob в явно заданном закрытом каталоге."""

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        trusted_model_safe_producers: Iterable[uuid.UUID | str] = (),
    ) -> None:
        self.root = Path(root)
        self.trusted_model_safe_producers = frozenset(
            _as_uuid(value) for value in trusted_model_safe_producers
        )
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            root_stat = self.root.lstat()
            if not stat.S_ISDIR(root_stat.st_mode):
                raise OSError("invalid root")
            os.chmod(self.root, 0o700, follow_symlinks=False)
        except OSError as exc:
            raise SwarmError(ErrorCode.dependency_unavailable) from exc

    def _root_fd(self) -> int:
        path_flag = getattr(os, "O_PATH", None)
        if path_flag is None:
            raise SwarmError(ErrorCode.dependency_unavailable)
        try:
            fd = os.open(
                self.root,
                path_flag | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            )
        except OSError as exc:
            raise SwarmError(ErrorCode.dependency_unavailable) from exc
        if not stat.S_ISDIR(os.fstat(fd).st_mode) or stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
            os.close(fd)
            raise SwarmError(ErrorCode.dependency_unavailable)
        return fd

    @staticmethod
    def _directory(parent_fd: int, name: str, *, create: bool) -> int:
        path_flag = getattr(os, "O_PATH", None)
        if path_flag is None:
            raise SwarmError(ErrorCode.dependency_unavailable)
        if create:
            try:
                os.mkdir(name, 0o700, dir_fd=parent_fd)
            except FileExistsError:
                pass
        try:
            fd = os.open(
                name,
                path_flag | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=parent_fd,
            )
        except OSError as exc:
            raise SwarmError(ErrorCode.dependency_unavailable) from exc
        directory_stat = os.fstat(fd)
        if not stat.S_ISDIR(directory_stat.st_mode):
            os.close(fd)
            raise SwarmError(ErrorCode.dependency_unavailable)
        if create:
            writable_fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=fd)
            try:
                os.fchmod(writable_fd, 0o700)
            finally:
                os.close(writable_fd)
        elif stat.S_IMODE(directory_stat.st_mode) != 0o700:
            os.close(fd)
            raise SwarmError(ErrorCode.dependency_unavailable)
        return fd

    @staticmethod
    def _write_all(fd: int, data: bytes) -> None:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write")
            view = view[written:]

    @staticmethod
    def _digest_fd(fd: int) -> tuple[str, int]:
        os.lseek(fd, 0, os.SEEK_SET)
        digest = hashlib.sha256()
        size = 0
        while chunk := os.read(fd, _CHUNK_SIZE):
            digest.update(chunk)
            size += len(chunk)
        return f"sha256:{digest.hexdigest()}", size

    @staticmethod
    def _scope_key(owner_id: uuid.UUID, classification: ArtifactClassification) -> str:
        seed = f"{owner_id}:{classification.value}".encode("ascii")
        return hashlib.sha256(seed).hexdigest()

    def _storage_key(
        self,
        owner_id: uuid.UUID | str,
        classification: ArtifactClassification | str,
        digest: str,
    ) -> str:
        owner = _as_uuid(owner_id)
        kind = _classification(classification)
        hex_digest = digest.removeprefix("sha256:")
        if (
            not digest.startswith("sha256:")
            or len(hex_digest) != 64
            or any(char not in "0123456789abcdef" for char in hex_digest)
        ):
            raise SwarmError(ErrorCode.validation_error)
        return f"blobs/{self._scope_key(owner, kind)}/{hex_digest[:2]}/{hex_digest}"

    def _ensure_blob(
        self,
        content: bytes,
        *,
        owner_id: uuid.UUID,
        classification: ArtifactClassification,
        digest: str,
    ) -> str:
        try:
            space.require_free_space(
                self.root,
                need_bytes=len(content),
                need_inodes=5,
                stat=space.statvfs,
            )
        except GuardViolation as violation:
            raise error_from_guard(violation) from None

        storage_key = self._storage_key(owner_id, classification, digest)
        filename = digest.removeprefix("sha256:")
        root_fd = self._root_fd()
        fds: list[int] = [root_fd]
        stage_name = f"{uuid.uuid4().hex}.tmp"
        stage_fd: int | None = None
        try:
            blobs_fd = self._directory(root_fd, "blobs", create=True)
            fds.append(blobs_fd)
            scope_fd = self._directory(
                blobs_fd, self._scope_key(owner_id, classification), create=True
            )
            fds.append(scope_fd)
            prefix_fd = self._directory(scope_fd, filename[:2], create=True)
            fds.append(prefix_fd)
            stage_fd = self._directory(root_fd, ".staging", create=True)
            fds.append(stage_fd)

            file_fd = os.open(
                stage_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=stage_fd,
            )
            try:
                self._write_all(file_fd, content)
                os.fchmod(file_fd, 0o600)
                os.fsync(file_fd)
            finally:
                os.close(file_fd)

            staged_fd = os.open(
                stage_name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                dir_fd=stage_fd,
            )
            try:
                staged_stat = os.fstat(staged_fd)
                if not stat.S_ISREG(staged_stat.st_mode) or stat.S_IMODE(staged_stat.st_mode) != 0o600:
                    raise SwarmError(ErrorCode.dependency_unavailable)
                actual_digest, actual_size = self._digest_fd(staged_fd)
            finally:
                os.close(staged_fd)
            if actual_digest != digest or actual_size != len(content):
                raise SwarmError(ErrorCode.dependency_unavailable)

            try:
                os.link(
                    stage_name,
                    filename,
                    src_dir_fd=stage_fd,
                    dst_dir_fd=prefix_fd,
                    follow_symlinks=False,
                )
            except FileExistsError:
                existing_fd = os.open(
                    filename,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                    dir_fd=prefix_fd,
                )
                try:
                    existing_stat = os.fstat(existing_fd)
                    if not stat.S_ISREG(existing_stat.st_mode) or stat.S_IMODE(existing_stat.st_mode) != 0o600:
                        raise SwarmError(ErrorCode.dependency_unavailable)
                    existing_digest, existing_size = self._digest_fd(existing_fd)
                finally:
                    os.close(existing_fd)
                if existing_digest != digest or existing_size != len(content):
                    raise SwarmError(ErrorCode.dependency_unavailable) from None

            os.unlink(stage_name, dir_fd=stage_fd)
            stage_rw = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=stage_fd)
            prefix_rw = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=prefix_fd)
            try:
                os.fsync(stage_rw)
                os.fsync(prefix_rw)
            finally:
                os.close(stage_rw)
                os.close(prefix_rw)
            return storage_key
        except SwarmError:
            raise
        except OSError as exc:
            raise SwarmError(ErrorCode.dependency_unavailable) from exc
        finally:
            if stage_fd is not None:
                try:
                    os.unlink(stage_name, dir_fd=stage_fd)
                except OSError:
                    pass
            for fd in reversed(fds):
                os.close(fd)

    def _blob_path(
        self,
        owner_id: uuid.UUID | str,
        classification: ArtifactClassification | str,
        digest: str,
    ) -> Path:
        return self.root.joinpath(*self._storage_key(owner_id, classification, digest).split("/"))

    def open_verified(
        self,
        *,
        owner_id: uuid.UUID | str,
        classification: ArtifactClassification | str,
        digest: str,
        expected_bytes: int,
    ) -> BinaryIO:
        storage_key = self._storage_key(owner_id, classification, digest)
        parts = storage_key.split("/")
        root_fd = self._root_fd()
        fds: list[int] = [root_fd]
        spool = tempfile.SpooledTemporaryFile(max_size=1024 * 1024, mode="w+b")
        try:
            current_fd = root_fd
            for part in parts[:-1]:
                current_fd = self._directory(current_fd, part, create=False)
                fds.append(current_fd)
            blob_fd = os.open(
                parts[-1],
                os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                dir_fd=current_fd,
            )
            try:
                blob_stat = os.fstat(blob_fd)
                if not stat.S_ISREG(blob_stat.st_mode) or stat.S_IMODE(blob_stat.st_mode) != 0o600:
                    raise SwarmError(ErrorCode.dependency_unavailable)
                digest_state = hashlib.sha256()
                size = 0
                while chunk := os.read(blob_fd, _CHUNK_SIZE):
                    digest_state.update(chunk)
                    spool.write(chunk)
                    size += len(chunk)
                actual_digest = f"sha256:{digest_state.hexdigest()}"
                if actual_digest != digest or size != expected_bytes:
                    raise SwarmError(ErrorCode.dependency_unavailable)
                spool.seek(0)
                return spool
            finally:
                os.close(blob_fd)
        except SwarmError:
            spool.close()
            raise
        except OSError as exc:
            spool.close()
            raise SwarmError(ErrorCode.dependency_unavailable) from exc
        finally:
            for fd in reversed(fds):
                os.close(fd)


def _dto(row: ArtifactRow, pins: Iterable[ArtifactPinRow] = ()) -> Artifact:
    return Artifact(
        artifact_id=str(row.artifact_id),
        revision=str(row.revision),
        owner_id=str(row.owner_id),
        task_id=str(row.task_id) if row.task_id is not None else None,
        content_digest=row.content_digest,
        bytes=row.bytes,
        mime_type=row.mime_type,
        classification=ArtifactClassification(row.classification),
        state=ArtifactState(row.state),
        derived_from=str(row.derived_from) if row.derived_from is not None else None,
        retention_pins=[RetentionPin(kind=pin.kind, ref_id=str(pin.ref_id)) for pin in pins],
        created_at=format_time(row.created_at),
    )


async def _pins(session: AsyncSession, artifact_id: uuid.UUID) -> list[ArtifactPinRow]:
    result = await session.scalars(
        select(ArtifactPinRow)
        .where(ArtifactPinRow.artifact_id == artifact_id)
        .order_by(ArtifactPinRow.kind, ArtifactPinRow.ref_id)
    )
    return list(result.all())


async def _emit_changed(
    session: AsyncSession,
    row: ArtifactRow,
    *,
    correlation_id: uuid.UUID | str | None,
) -> None:
    event = events.DomainEvent(
        event_type=EventType.artifact_changed.value,
        entity_type=EntityType.artifact.value,
        entity_id=row.artifact_id,
        entity_revision=row.revision,
        correlation_id=_as_uuid(correlation_id or uuid.uuid4()),
        payload={"invalidate": True, "reason": "changed"},
        task_id=row.task_id,
        artifact_ids=(row.artifact_id,),
    )
    await events.emit(session, event)


async def list_task_artifacts(
    session: AsyncSession, *, owner_id: uuid.UUID | str, task_id: uuid.UUID | str, limit: int = 200
) -> list[Artifact]:
    """Доступные файлы задачи для владельца (метаданные); секретные не показываются."""
    rows = await session.scalars(
        select(ArtifactRow)
        .join(ArtifactTaskRow, ArtifactTaskRow.artifact_id == ArtifactRow.artifact_id)
        .where(
            ArtifactRow.owner_id == _as_uuid(owner_id),
            ArtifactTaskRow.task_id == _as_uuid(task_id),
            ArtifactRow.state == ArtifactState.available.value,
            ArtifactRow.classification != ArtifactClassification.secret.value,
        )
        .order_by(ArtifactRow.created_at, ArtifactRow.artifact_id)
        .limit(limit)
    )
    return [_dto(row) for row in rows]


async def _link_task(session: AsyncSession, artifact_id: uuid.UUID, task_id: uuid.UUID | None) -> None:
    if task_id is None:
        return
    await session.execute(
        pg_insert(ArtifactTaskRow)
        .values(artifact_id=artifact_id, task_id=task_id)
        .on_conflict_do_nothing(index_elements=[ArtifactTaskRow.artifact_id, ArtifactTaskRow.task_id])
    )


async def list_owner_artifacts(
    session: AsyncSession, *, owner_id: uuid.UUID | str, before: tuple[datetime, uuid.UUID] | None = None, limit: int = 50
) -> tuple[list[Artifact], tuple[datetime, uuid.UUID] | None]:
    """Файлы владельца, новые сверху, страницами по ключу (время, id); секретные и недоступные не показываются.
    Второй элемент — ключ следующей страницы или None, если страница последняя."""
    query = select(ArtifactRow).where(
        ArtifactRow.owner_id == _as_uuid(owner_id),
        ArtifactRow.state == ArtifactState.available.value,
        ArtifactRow.classification != ArtifactClassification.secret.value,
    )
    if before is not None:
        query = query.where(tuple_(ArtifactRow.created_at, ArtifactRow.artifact_id) < tuple_(before[0], before[1]))
    rows = list(await session.scalars(query.order_by(ArtifactRow.created_at.desc(), ArtifactRow.artifact_id.desc()).limit(limit + 1)))
    page = rows[:limit]
    more = (page[-1].created_at, page[-1].artifact_id) if len(rows) > limit else None
    return [_dto(row) for row in page], more


async def find_artifact_by_digest(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID | str,
    content_digest: str,
    classification: ArtifactClassification | str = ArtifactClassification.owner_private,
    task_id: uuid.UUID | str | None = None,
) -> Artifact | None:
    """Дедуп-поиск `put_artifact` без записи: доступный артефакт владельца с тем же содержимым.

    При заданном `task_id` артефакт обязан быть привязан к этой задаче (`artifact_tasks`):
    идемпотентный повтор побочного эффекта возвращает результат именно своей операции, а не
    чужой артефакт с тем же содержимым.
    """
    query = select(ArtifactRow).where(
        ArtifactRow.owner_id == _as_uuid(owner_id),
        ArtifactRow.classification == _classification(classification).value,
        ArtifactRow.content_digest == content_digest,
        ArtifactRow.state == ArtifactState.available.value,
    )
    if task_id is not None:
        query = query.join(
            ArtifactTaskRow, ArtifactTaskRow.artifact_id == ArtifactRow.artifact_id
        ).where(ArtifactTaskRow.task_id == _as_uuid(task_id))
    row = await session.scalar(query)
    if row is None:
        return None
    return _dto(row, await _pins(session, row.artifact_id))


async def put_artifact(
    session: AsyncSession,
    storage: ArtifactStorage,
    *,
    owner_id: uuid.UUID | str,
    created_by: uuid.UUID | str,
    content: bytes,
    mime_type: str,
    classification: ArtifactClassification | str = ArtifactClassification.owner_private,
    task_id: uuid.UUID | str | None = None,
    derived_from: uuid.UUID | str | None = None,
    correlation_id: uuid.UUID | str | None = None,
    max_bytes: int = MAX_ARTIFACT_BYTES,
    emit_event: bool = True,
    join_transaction: bool = False,
) -> Artifact:
    """Сначала фиксирует CAS blob, затем добавляет метаданные в caller transaction.

    `join_transaction` позволяет записать метаданные под уже взятой блокировкой.
    При откате метаданные исчезнут, а не связанный с ними CAS blob может остаться.
    """
    if session.in_transaction() and not join_transaction:
        raise SwarmError(ErrorCode.state_conflict)
    if not isinstance(content, bytes) or not isinstance(max_bytes, int) or max_bytes < 0:
        raise SwarmError(ErrorCode.validation_error)
    if len(content) > max_bytes:
        raise SwarmError(ErrorCode.payload_too_large)

    owner = _as_uuid(owner_id)
    creator = _as_uuid(created_by)
    task = _as_uuid(task_id) if task_id is not None else None
    parent = _as_uuid(derived_from) if derived_from is not None else None
    kind = _classification(classification)
    _checked_metadata(mime_type, kind)
    if kind is ArtifactClassification.model_safe and creator not in storage.trusted_model_safe_producers:
        raise SwarmError(ErrorCode.forbidden)
    if kind is not ArtifactClassification.secret:
        text_content = content.decode("utf-8", errors="ignore")
        scan_target: Any = text_content
        if mime_type == "application/json":
            try:
                scan_target = strict_json_loads(text_content)
            except (TypeError, ValueError):
                pass
        try:
            assert_no_secrets(scan_target, rule="B7")
        except GuardViolation as violation:
            raise error_from_guard(violation) from None

    digest = f"sha256:{hashlib.sha256(content).hexdigest()}"
    storage_key = storage._ensure_blob(
        content,
        owner_id=owner,
        classification=kind,
        digest=digest,
    )

    existing = await session.scalar(
        select(ArtifactRow).where(
            ArtifactRow.owner_id == owner,
            ArtifactRow.classification == kind.value,
            ArtifactRow.content_digest == digest,
        )
    )
    if existing is not None:
        if existing.state != ArtifactState.available.value or existing.storage_key != storage_key:
            raise SwarmError(ErrorCode.state_conflict)
        await _link_task(session, existing.artifact_id, task)
        return _dto(existing, await _pins(session, existing.artifact_id))

    row = ArtifactRow(
        artifact_id=uuid.uuid4(),
        owner_id=owner,
        created_by=creator,
        task_id=task,
        content_digest=digest,
        bytes=len(content),
        mime_type=mime_type,
        classification=kind.value,
        state=ArtifactState.staged.value,
        derived_from=parent,
        storage_key=storage_key,
    )
    try:
        async with session.begin_nested():
            session.add(row)
            await session.flush()
            row.state = ArtifactState.available.value
            await session.flush()
            await _link_task(session, row.artifact_id, task)
    except IntegrityError:
        existing = await session.scalar(
            select(ArtifactRow).where(
                ArtifactRow.owner_id == owner,
                ArtifactRow.classification == kind.value,
                ArtifactRow.content_digest == digest,
            )
        )
        if existing is None or existing.state != ArtifactState.available.value:
            raise SwarmError(ErrorCode.state_conflict) from None
        await _link_task(session, existing.artifact_id, task)
        return _dto(existing, await _pins(session, existing.artifact_id))

    if emit_event:
        await _emit_changed(session, row, correlation_id=correlation_id)
    return _dto(row)


async def get_artifact_meta(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID | str,
    artifact_id: uuid.UUID | str,
    include_secret: bool = False,
) -> Artifact:
    owner = _as_uuid(owner_id)
    artifact = _as_uuid(artifact_id)
    row = await session.scalar(
        select(ArtifactRow).where(
            ArtifactRow.artifact_id == artifact,
            ArtifactRow.owner_id == owner,
            ArtifactRow.state == ArtifactState.available.value,
        )
    )
    if row is None or (row.classification == ArtifactClassification.secret.value and not include_secret):
        raise SwarmError(ErrorCode.not_found)
    return _dto(row, await _pins(session, row.artifact_id))


def open_artifact(
    storage: ArtifactStorage,
    metadata: Artifact,
) -> BinaryIO:
    """Проверяет digest и размер целого потока до выдачи первого байта."""
    if metadata.state is not ArtifactState.available:
        raise SwarmError(ErrorCode.not_found)
    if metadata.classification is ArtifactClassification.secret:
        raise SwarmError(ErrorCode.forbidden)
    return storage.open_verified(
        owner_id=metadata.owner_id,
        classification=metadata.classification,
        digest=metadata.content_digest,
        expected_bytes=metadata.bytes,
    )


async def pin_artifact(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID | str,
    artifact_id: uuid.UUID | str,
    kind: PinKind | str,
    ref_id: uuid.UUID | str,
) -> RetentionPin:
    owner = _as_uuid(owner_id)
    artifact = _as_uuid(artifact_id)
    reference = _as_uuid(ref_id)
    pin_kind = _pin_kind(kind)
    row = await session.scalar(
        select(ArtifactRow).where(
            ArtifactRow.artifact_id == artifact,
            ArtifactRow.owner_id == owner,
            ArtifactRow.state == ArtifactState.available.value,
        )
    )
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    existing = await session.scalar(
        select(ArtifactPinRow).where(
            ArtifactPinRow.artifact_id == artifact,
            ArtifactPinRow.owner_id == owner,
            ArtifactPinRow.kind == pin_kind.value,
            ArtifactPinRow.ref_id == reference,
        )
    )
    if existing is None:
        item = ArtifactPinRow(
            pin_id=uuid.uuid4(),
            artifact_id=artifact,
            owner_id=owner,
            kind=pin_kind.value,
            ref_id=reference,
        )
        inserted = False
        try:
            async with session.begin_nested():
                session.add(item)
                await session.flush()
            inserted = True
        except IntegrityError:
            pass
        if inserted:
            await _emit_changed(session, row, correlation_id=None)
    return RetentionPin(kind=pin_kind, ref_id=str(reference))


async def unpin_artifact(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID | str,
    artifact_id: uuid.UUID | str,
    kind: PinKind | str,
    ref_id: uuid.UUID | str,
) -> None:
    owner = _as_uuid(owner_id)
    artifact = _as_uuid(artifact_id)
    pin_kind = _pin_kind(kind)
    reference = _as_uuid(ref_id)
    row = await session.scalar(
        select(ArtifactRow).where(
            ArtifactRow.artifact_id == artifact,
            ArtifactRow.owner_id == owner,
            ArtifactRow.state == ArtifactState.available.value,
        )
    )
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    result = await session.execute(
        delete(ArtifactPinRow)
        .where(
            ArtifactPinRow.artifact_id == artifact,
            ArtifactPinRow.owner_id == owner,
            ArtifactPinRow.kind == pin_kind.value,
            ArtifactPinRow.ref_id == reference,
        )
        .returning(ArtifactPinRow.pin_id)
    )
    if result.scalar_one_or_none() is None:
        raise SwarmError(ErrorCode.not_found)
    await _emit_changed(session, row, correlation_id=None)


async def list_pins(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID | str,
    artifact_id: uuid.UUID | str,
) -> list[RetentionPin]:
    owner = _as_uuid(owner_id)
    artifact = _as_uuid(artifact_id)
    row = await session.scalar(
        select(ArtifactRow).where(
            ArtifactRow.artifact_id == artifact,
            ArtifactRow.owner_id == owner,
            ArtifactRow.state == ArtifactState.available.value,
        )
    )
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    pins = await session.scalars(
        select(ArtifactPinRow)
        .where(
            ArtifactPinRow.artifact_id == artifact,
            ArtifactPinRow.owner_id == owner,
        )
        .order_by(ArtifactPinRow.kind, ArtifactPinRow.ref_id)
    )
    return [RetentionPin(kind=item.kind, ref_id=str(item.ref_id)) for item in pins.all()]


__all__ = [
    "ArtifactStorage",
    "get_artifact_meta",
    "list_pins",
    "open_artifact",
    "pin_artifact",
    "put_artifact",
    "unpin_artifact",
]
