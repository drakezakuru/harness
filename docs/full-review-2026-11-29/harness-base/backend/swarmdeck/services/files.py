"""C17: allowlisted files, CAS saves and descriptor-safe reads/history."""

from __future__ import annotations

import hashlib
import mimetypes
import os
import stat
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards import space
from dontdo.guards.base import GuardViolation
from dontdo.guards.paths import open_parent_at, open_regular_file, safe_relative_name
from dontdo.guards.secrets import assert_no_secrets
from swarmdeck.core.models.artifacts import (
    ArtifactRow,
    FileVersionRow,
    FileWriteIntentRow,
    ProtectedFileRow,
)
from swarmdeck.services import events
from swarmdeck.services.artifacts import ArtifactStorage, put_artifact
from swarmdeck.wire.c08_outbox import EntityType, EventType
from swarmdeck.wire.c17_artifacts import ArtifactClassification, FileMetadata
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard
from swarmdeck.wire.types import INT64_MAX, rev_to_int

MAX_FILE_BYTES = 2 * 1024 * 1024
_CHUNK_SIZE = 64 * 1024
_ALLOWED_ACTIONS = ("read", "write", "history")


@dataclass(slots=True)
class PendingFileWrite:
    """Внутренний handle между commit вызывающего кода, заменой и финализацией."""

    intent_id: uuid.UUID
    file_id: uuid.UUID
    owner_id: uuid.UUID
    root_id: uuid.UUID
    relative_name: str
    expected_digest: str
    target_digest: str
    target_bytes: int
    staging_name: str
    published: bool = False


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


def _safe_name(value: str) -> str:
    try:
        safe_name = safe_relative_name(value)
        assert_no_secrets({"relative_name": safe_name}, rule="B7")
        return safe_name
    except GuardViolation as violation:
        raise error_from_guard(violation) from None


def _root_path(roots: Mapping[uuid.UUID | str, str | os.PathLike[str]], root_id: uuid.UUID) -> Path:
    for key, path in roots.items():
        if _as_uuid(key) == root_id:
            return Path(path)
    raise SwarmError(ErrorCode.not_found)


def _open_root(path: Path) -> int:
    path_flag = getattr(os, "O_PATH", None)
    if path_flag is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    try:
        fd = os.open(path, path_flag | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise SwarmError(ErrorCode.dependency_unavailable) from exc
    if not stat.S_ISDIR(os.fstat(fd).st_mode):
        os.close(fd)
        raise SwarmError(ErrorCode.dependency_unavailable)
    return fd


def _hash_bytes(content: bytes) -> str:
    return f"sha256:{hashlib.sha256(content).hexdigest()}"


def _read_fd(fd: int, *, max_bytes: int) -> bytes:
    os.lseek(fd, 0, os.SEEK_SET)
    chunks: list[bytes] = []
    size = 0
    while chunk := os.read(fd, min(_CHUNK_SIZE, max_bytes + 1 - size)):
        size += len(chunk)
        if size > max_bytes:
            raise SwarmError(ErrorCode.payload_too_large)
        chunks.append(chunk)
    return b"".join(chunks)


def _validate_content(text: str, classification: ArtifactClassification) -> bytes:
    if not isinstance(text, str):
        raise SwarmError(ErrorCode.validation_error)
    content = text.encode("utf-8")
    if len(content) > MAX_FILE_BYTES:
        raise SwarmError(ErrorCode.payload_too_large)
    if classification is not ArtifactClassification.secret:
        try:
            assert_no_secrets(text, rule="B7")
        except GuardViolation as violation:
            raise error_from_guard(violation) from None
    return content


def _metadata(row: ProtectedFileRow, *, actions: tuple[str, ...] | None = None) -> FileMetadata:
    return FileMetadata(
        file_id=str(row.file_id),
        root_id=str(row.root_id),
        revision=str(row.revision),
        relative_name=row.relative_name,
        content_digest=row.content_digest,
        bytes=row.bytes,
        classification=ArtifactClassification(row.classification),
        allowed_actions=list(actions if actions is not None else row.allowed_actions),
    )


def _safe_root_and_name(
    roots: Mapping[uuid.UUID | str, str | os.PathLike[str]], root_id: uuid.UUID, name: str
) -> tuple[Path, str]:
    return _root_path(roots, root_id), _safe_name(name)


def _text_mime_type(name: str) -> str:
    suffix = Path(name).suffix.lower()
    mapping = {
        ".html": "text/html",
        ".htm": "text/html",
        ".json": "application/json",
        ".md": "text/markdown",
        ".markdown": "text/markdown",
        ".svg": "image/svg+xml",
        ".txt": "text/plain",
    }
    guessed, _encoding = mimetypes.guess_type(name)
    return mapping.get(suffix, guessed if guessed in {
        "application/json", "text/html", "text/markdown", "image/svg+xml", "text/plain"
    } else "text/plain")


async def _emit_file_saved(
    session: AsyncSession,
    artifact: ArtifactRow,
    *,
    correlation_id: uuid.UUID | str | None,
) -> None:
    try:
        correlation = _as_uuid(correlation_id) if correlation_id is not None else uuid.uuid4()
    except SwarmError:
        raise
    await events.emit(
        session,
        events.DomainEvent(
            event_type=EventType.artifact_changed.value,
            entity_type=EntityType.artifact.value,
            entity_id=artifact.artifact_id,
            entity_revision=artifact.revision,
            correlation_id=correlation,
            payload={"invalidate": True, "reason": "changed"},
            artifact_ids=(artifact.artifact_id,),
        ),
    )


async def register_file(
    session: AsyncSession,
    storage: ArtifactStorage,
    roots: Mapping[uuid.UUID | str, str | os.PathLike[str]],
    *,
    owner_id: uuid.UUID | str,
    root_id: uuid.UUID | str,
    relative_name: str,
    classification: ArtifactClassification | str = ArtifactClassification.owner_private,
    correlation_id: uuid.UUID | str | None = None,
) -> FileMetadata:
    """Регистрирует существующий обычный UTF-8 файл и закрепляет его первую версию."""
    if session.in_transaction():
        raise SwarmError(ErrorCode.state_conflict)
    owner = _as_uuid(owner_id)
    root = _as_uuid(root_id)
    kind = _classification(classification)
    root_path, name = _safe_root_and_name(roots, root, relative_name)
    root_fd = _open_root(root_path)
    try:
        try:
            file_fd = open_regular_file(root_fd, name)
        except GuardViolation as violation:
            raise error_from_guard(violation) from None
        try:
            content = _read_fd(file_fd, max_bytes=MAX_FILE_BYTES)
        finally:
            os.close(file_fd)
    finally:
        os.close(root_fd)
    try:
        text_value = content.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise SwarmError(ErrorCode.validation_error) from exc
    if kind is not ArtifactClassification.secret:
        _validate_content(text_value, kind)

    artifact = await put_artifact(
        session,
        storage,
        owner_id=owner,
        created_by=owner,
        content=content,
        mime_type=_text_mime_type(name),
        classification=kind,
        correlation_id=correlation_id,
        max_bytes=MAX_FILE_BYTES,
        emit_event=False,
    )
    row = ProtectedFileRow(
        file_id=uuid.uuid4(),
        owner_id=owner,
        root_id=root,
        relative_name=name,
        revision=1,
        content_digest=artifact.content_digest,
        bytes=len(content),
        classification=kind.value,
        allowed_actions=list(_ALLOWED_ACTIONS),
        current_artifact_id=_as_uuid(artifact.artifact_id),
    )
    try:
        async with session.begin_nested():
            session.add(row)
            await session.flush()
            session.add(
                FileVersionRow(
                    file_id=row.file_id,
                    revision=1,
                    artifact_id=_as_uuid(artifact.artifact_id),
                    content_digest=artifact.content_digest,
                    bytes=len(content),
                    classification=kind.value,
                )
            )
            await session.flush()
    except IntegrityError:
        raise SwarmError(ErrorCode.state_conflict) from None
    artifact_row = await session.get(ArtifactRow, _as_uuid(artifact.artifact_id))
    if artifact_row is not None:
        await _emit_file_saved(session, artifact_row, correlation_id=correlation_id)
    return _metadata(row)


async def get_file_meta(
    session: AsyncSession,
    roots: Mapping[uuid.UUID | str, str | os.PathLike[str]],
    *,
    owner_id: uuid.UUID | str,
    file_id: uuid.UUID | str,
    model_safe_only: bool = False,
) -> FileMetadata:
    owner = _as_uuid(owner_id)
    file_key = _as_uuid(file_id)
    row = await session.scalar(
        select(ProtectedFileRow).where(
            ProtectedFileRow.file_id == file_key,
            ProtectedFileRow.owner_id == owner,
        )
    )
    if row is None or (model_safe_only and row.classification != ArtifactClassification.model_safe.value):
        raise SwarmError(ErrorCode.not_found)
    _root_path(roots, row.root_id)
    pending = await session.scalar(
        select(FileWriteIntentRow.intent_id).where(FileWriteIntentRow.file_id == row.file_id)
    )
    if pending is not None:
        raise SwarmError(ErrorCode.state_conflict)
    return _metadata(row)


async def read_file(
    session: AsyncSession,
    roots: Mapping[uuid.UUID | str, str | os.PathLike[str]],
    *,
    owner_id: uuid.UUID | str,
    file_id: uuid.UUID | str,
    model_safe_only: bool = False,
) -> tuple[FileMetadata, str]:
    metadata = await get_file_meta(
        session,
        roots,
        owner_id=owner_id,
        file_id=file_id,
        model_safe_only=model_safe_only,
    )
    return metadata, read_file_content(roots, metadata)


def read_file_content(
    roots: Mapping[uuid.UUID | str, str | os.PathLike[str]], metadata: FileMetadata
) -> str:
    """Читает DTO-файл после закрытия DB-сессии и сверяет digest/размер."""
    root_id = _as_uuid(metadata.root_id)
    root_path, name = _safe_root_and_name(roots, root_id, metadata.relative_name)
    root_fd = _open_root(root_path)
    try:
        try:
            file_fd = open_regular_file(root_fd, name)
        except GuardViolation as violation:
            raise error_from_guard(violation) from None
        try:
            content = _read_fd(file_fd, max_bytes=MAX_FILE_BYTES)
        finally:
            os.close(file_fd)
    finally:
        os.close(root_fd)
    if len(content) != metadata.bytes or _hash_bytes(content) != metadata.content_digest:
        raise SwarmError(ErrorCode.dependency_unavailable)
    try:
        return content.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise SwarmError(ErrorCode.dependency_unavailable) from exc


async def list_files(
    session: AsyncSession,
    roots: Mapping[uuid.UUID | str, str | os.PathLike[str]],
    *,
    owner_id: uuid.UUID | str,
    root_id: uuid.UUID | str,
    model_safe_only: bool = False,
) -> list[FileMetadata]:
    owner = _as_uuid(owner_id)
    root = _as_uuid(root_id)
    _root_path(roots, root)
    query = select(ProtectedFileRow).where(
        ProtectedFileRow.owner_id == owner,
        ProtectedFileRow.root_id == root,
    )
    if model_safe_only:
        query = query.where(ProtectedFileRow.classification == ArtifactClassification.model_safe.value)
    query = query.order_by(ProtectedFileRow.relative_name, ProtectedFileRow.file_id)
    rows = list((await session.scalars(query)).all())
    if not rows:
        return []
    pending = await session.scalars(
        select(FileWriteIntentRow.file_id).where(
            FileWriteIntentRow.file_id.in_([row.file_id for row in rows])
        )
    )
    if pending.first() is not None:
        raise SwarmError(ErrorCode.state_conflict)
    return [_metadata(row) for row in rows]


async def history(
    session: AsyncSession,
    roots: Mapping[uuid.UUID | str, str | os.PathLike[str]],
    *,
    owner_id: uuid.UUID | str,
    file_id: uuid.UUID | str,
    model_safe_only: bool = False,
) -> list[FileMetadata]:
    owner = _as_uuid(owner_id)
    file_key = _as_uuid(file_id)
    row = await session.scalar(
        select(ProtectedFileRow).where(
            ProtectedFileRow.file_id == file_key,
            ProtectedFileRow.owner_id == owner,
        )
    )
    if row is None or (model_safe_only and row.classification != ArtifactClassification.model_safe.value):
        raise SwarmError(ErrorCode.not_found)
    _root_path(roots, row.root_id)
    pending = await session.scalar(
        select(FileWriteIntentRow.intent_id).where(FileWriteIntentRow.file_id == row.file_id)
    )
    if pending is not None:
        raise SwarmError(ErrorCode.state_conflict)
    versions = await session.scalars(
        select(FileVersionRow)
        .where(FileVersionRow.file_id == file_key)
        .order_by(FileVersionRow.revision)
    )
    return [
        FileMetadata(
            file_id=str(row.file_id),
            root_id=str(row.root_id),
            revision=str(version.revision),
            relative_name=row.relative_name,
            content_digest=version.content_digest,
            bytes=version.bytes,
            classification=ArtifactClassification(version.classification),
            allowed_actions=["read", "history"],
        )
        for version in versions.all()
    ]


def _stage_file(root_path: Path, name: str, staging_name: str, content: bytes) -> None:
    try:
        space.require_free_space(
            root_path,
            need_bytes=len(content),
            need_inodes=1,
            stat=space.statvfs,
        )
    except GuardViolation as violation:
        raise error_from_guard(violation) from None

    root_fd = _open_root(root_path)
    try:
        try:
            parent_fd, _basename = open_parent_at(root_fd, name)
        except GuardViolation as violation:
            raise error_from_guard(violation) from None
        try:
            file_fd = os.open(
                staging_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=parent_fd,
            )
            try:
                view = memoryview(content)
                while view:
                    written = os.write(file_fd, view)
                    if written <= 0:
                        raise OSError("short write")
                    view = view[written:]
                os.fchmod(file_fd, 0o600)
                os.fsync(file_fd)
            finally:
                os.close(file_fd)
            directory_fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=parent_fd)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            os.close(parent_fd)
    except SwarmError:
        raise
    except OSError as exc:
        raise SwarmError(ErrorCode.dependency_unavailable) from exc
    finally:
        os.close(root_fd)


def _remove_staged_file(root_path: Path, name: str, staging_name: str) -> None:
    try:
        root_fd = _open_root(root_path)
        try:
            parent_fd, _basename = open_parent_at(root_fd, name)
            try:
                os.unlink(staging_name, dir_fd=parent_fd)
            finally:
                os.close(parent_fd)
        finally:
            os.close(root_fd)
    except (OSError, GuardViolation, SwarmError):
        return


async def write_file(
    session: AsyncSession,
    storage: ArtifactStorage,
    roots: Mapping[uuid.UUID | str, str | os.PathLike[str]],
    metadata: FileMetadata,
    *,
    owner_id: uuid.UUID | str,
    expected_revision: str,
    expected_digest: str,
    text: str,
    correlation_id: uuid.UUID | str | None = None,
) -> PendingFileWrite:
    """Создаёт CAS-intent; вызывающий коммитит до публикации и финализации."""
    if session.in_transaction():
        raise SwarmError(ErrorCode.state_conflict)
    owner = _as_uuid(owner_id)
    file_key = _as_uuid(metadata.file_id)
    root = _as_uuid(metadata.root_id)
    name = _safe_name(metadata.relative_name)
    try:
        expected_version = rev_to_int(expected_revision)
    except (TypeError, ValueError) as exc:
        raise SwarmError(ErrorCode.validation_error) from exc
    if expected_version >= INT64_MAX:
        raise SwarmError(ErrorCode.validation_error)
    if metadata.revision != expected_revision or metadata.content_digest != expected_digest:
        raise SwarmError(ErrorCode.stale_revision, current_revision=metadata.revision)
    if "write" not in metadata.allowed_actions:
        raise SwarmError(ErrorCode.forbidden)
    kind = _classification(metadata.classification)
    content = _validate_content(text, kind)
    root_path = _root_path(roots, root)
    intent_id = uuid.uuid4()
    staging_name = f".swarmdeck-{intent_id.hex}.stage"

    root_fd = _open_root(root_path)
    try:
        try:
            current_fd = open_regular_file(root_fd, name)
        except GuardViolation as violation:
            raise error_from_guard(violation) from None
        try:
            current_content = _read_fd(current_fd, max_bytes=MAX_FILE_BYTES)
        finally:
            os.close(current_fd)
    finally:
        os.close(root_fd)
    if len(current_content) != metadata.bytes or _hash_bytes(current_content) != expected_digest:
        raise SwarmError(ErrorCode.stale_revision, current_revision=metadata.revision)

    _stage_file(root_path, name, staging_name, content)
    staged = False
    try:
        artifact = await put_artifact(
            session,
            storage,
            owner_id=owner,
            created_by=owner,
            content=content,
            mime_type=_text_mime_type(name),
            classification=kind,
            task_id=None,
            correlation_id=correlation_id,
            max_bytes=MAX_FILE_BYTES,
            emit_event=False,
        )
        target_revision = expected_version + 1
        try:
            async with session.begin_nested():
                result = await session.execute(
                    update(ProtectedFileRow)
                    .where(
                        ProtectedFileRow.file_id == file_key,
                        ProtectedFileRow.owner_id == owner,
                        ProtectedFileRow.root_id == root,
                        ProtectedFileRow.relative_name == name,
                        ProtectedFileRow.revision == expected_version,
                        ProtectedFileRow.content_digest == expected_digest,
                        ProtectedFileRow.allowed_actions.contains(["write"]),
                    )
                    .values(
                        revision=target_revision,
                        content_digest=artifact.content_digest,
                        bytes=len(content),
                        current_artifact_id=_as_uuid(artifact.artifact_id),
                        updated_at=func.now(),
                    )
                    .returning(ProtectedFileRow.file_id)
                )
                if result.scalar_one_or_none() is None:
                    current = await session.scalar(
                        select(ProtectedFileRow).where(
                            ProtectedFileRow.file_id == file_key,
                            ProtectedFileRow.owner_id == owner,
                        )
                    )
                    if current is None:
                        raise SwarmError(ErrorCode.not_found)
                    raise SwarmError(
                        ErrorCode.stale_revision,
                        current_revision=str(current.revision),
                    )
                session.add(
                    FileVersionRow(
                        file_id=file_key,
                        revision=target_revision,
                        artifact_id=_as_uuid(artifact.artifact_id),
                        content_digest=artifact.content_digest,
                        bytes=len(content),
                        classification=kind.value,
                    )
                )
                session.add(
                    FileWriteIntentRow(
                        intent_id=intent_id,
                        file_id=file_key,
                        expected_revision=expected_version,
                        expected_digest=expected_digest,
                        target_revision=target_revision,
                        content_artifact_id=_as_uuid(artifact.artifact_id),
                        target_digest=artifact.content_digest,
                        target_bytes=len(content),
                        staging_name=staging_name,
                    )
                )
                await session.flush()
        except IntegrityError:
            current = await session.scalar(
                select(ProtectedFileRow).where(
                    ProtectedFileRow.file_id == file_key,
                    ProtectedFileRow.owner_id == owner,
                )
            )
            if current is None:
                raise SwarmError(ErrorCode.not_found) from None
            raise SwarmError(ErrorCode.stale_revision, current_revision=str(current.revision)) from None
        staged = True
        return PendingFileWrite(
            intent_id=intent_id,
            file_id=file_key,
            owner_id=owner,
            root_id=root,
            relative_name=name,
            expected_digest=expected_digest,
            target_digest=artifact.content_digest,
            target_bytes=len(content),
            staging_name=staging_name,
        )
    finally:
        if not staged:
            _remove_staged_file(root_path, name, staging_name)


def publish_file_write(
    roots: Mapping[uuid.UUID | str, str | os.PathLike[str]], pending: PendingFileWrite
) -> None:
    """Публикует staged-файл атомарной заменой без открытой DB-транзакции."""
    if pending.staging_name != f".swarmdeck-{pending.intent_id.hex}.stage":
        raise SwarmError(ErrorCode.validation_error)
    root_path = _root_path(roots, pending.root_id)
    root_fd = _open_root(root_path)
    try:
        try:
            parent_fd, basename = open_parent_at(root_fd, pending.relative_name)
        except GuardViolation as violation:
            raise error_from_guard(violation) from None
        try:
            current_fd = open_regular_file(root_fd, pending.relative_name)
            try:
                current = _read_fd(current_fd, max_bytes=MAX_FILE_BYTES)
            finally:
                os.close(current_fd)
            current_digest = _hash_bytes(current)
            if current_digest == pending.target_digest and len(current) == pending.target_bytes:
                try:
                    os.unlink(pending.staging_name, dir_fd=parent_fd)
                except FileNotFoundError:
                    pass
                pending.published = True
                return
            if current_digest != pending.expected_digest:
                raise SwarmError(ErrorCode.dependency_unavailable)

            staged_fd = os.open(
                pending.staging_name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                dir_fd=parent_fd,
            )
            try:
                staged_stat = os.fstat(staged_fd)
                if not stat.S_ISREG(staged_stat.st_mode):
                    raise SwarmError(ErrorCode.dependency_unavailable)
                staged = _read_fd(staged_fd, max_bytes=MAX_FILE_BYTES)
                if (
                    stat.S_IMODE(staged_stat.st_mode) != 0o600
                    or len(staged) != pending.target_bytes
                    or _hash_bytes(staged) != pending.target_digest
                ):
                    raise SwarmError(ErrorCode.dependency_unavailable)
            finally:
                os.close(staged_fd)
            os.replace(
                pending.staging_name,
                basename,
                src_dir_fd=parent_fd,
                dst_dir_fd=parent_fd,
            )
            directory_fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=parent_fd)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            pending.published = True
        except GuardViolation as violation:
            raise error_from_guard(violation) from None
        except OSError as exc:
            raise SwarmError(ErrorCode.dependency_unavailable) from exc
        finally:
            os.close(parent_fd)
    finally:
        os.close(root_fd)


async def finalize_file_write(
    session: AsyncSession,
    pending: PendingFileWrite,
    *,
    correlation_id: uuid.UUID | str | None = None,
) -> FileMetadata:
    """Снимает intent после атомарной замены; транзакцией владеет вызывающий код."""
    if not pending.published:
        raise SwarmError(ErrorCode.state_conflict)
    intent = await session.scalar(
        select(FileWriteIntentRow).where(
            FileWriteIntentRow.intent_id == pending.intent_id,
            FileWriteIntentRow.file_id == pending.file_id,
        )
    )
    row = await session.scalar(
        select(ProtectedFileRow).where(
            ProtectedFileRow.file_id == pending.file_id,
            ProtectedFileRow.owner_id == pending.owner_id,
        )
    )
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    if intent is None:
        if row.content_digest == pending.target_digest:
            return _metadata(row)
        raise SwarmError(ErrorCode.state_conflict)
    if (
        intent.expected_digest != pending.expected_digest
        or intent.target_digest != pending.target_digest
        or intent.target_bytes != pending.target_bytes
        or row.content_digest != pending.target_digest
    ):
        raise SwarmError(ErrorCode.state_conflict)
    artifact = await session.get(ArtifactRow, intent.content_artifact_id)
    if artifact is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    await session.delete(intent)
    await session.flush()
    await _emit_file_saved(session, artifact, correlation_id=correlation_id)
    return _metadata(row)


__all__ = [
    "MAX_FILE_BYTES",
    "PendingFileWrite",
    "finalize_file_write",
    "get_file_meta",
    "history",
    "list_files",
    "publish_file_write",
    "read_file",
    "read_file_content",
    "register_file",
    "write_file",
]
