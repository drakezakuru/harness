"""C20: append-only журнал запусков с seq, границами доступа и retention pins."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterable
from typing import Any, Literal

from pydantic import ValidationError
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards.base import GuardViolation
from dontdo.guards.journal import (
    assert_can_read_session,
    assert_summary_size,
    assert_truncation_metadata,
)
from dontdo.guards.secrets import assert_no_secrets
from swarmdeck.core.models.core import AgentRun, ExternalOperation, Task
from swarmdeck.core.models.journal import JournalEntry, RollbackPoint, SessionRun
from swarmdeck.services import approvals, events
from swarmdeck.wire import c20_journal as dto
from swarmdeck.wire.c05_approval import ApprovalKind
from swarmdeck.wire.enums import TERMINAL_TASK_STATES, ResultOutcome, Role
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard, error_from_validation
from swarmdeck.wire.types import format_time, int_to_rev

UNRESOLVED_OPERATIONS = frozenset({"prepared", "dispatched", "unknown"})
TERMINAL_RUNS = frozenset({"finished", "failed", "cancelled"})


def _guard(check, **kwargs: Any) -> None:
    try:
        check(**kwargs)
    except GuardViolation as violation:
        raise error_from_guard(violation) from violation


def _no_secrets(**fields: Any) -> None:
    _guard(assert_no_secrets, obj={key: value for key, value in fields.items() if value is not None}, rule="B7")


def _uuid(value: uuid.UUID | str | None) -> uuid.UUID | None:
    if value is None or isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(value)
    except (ValueError, TypeError, AttributeError) as exc:
        raise SwarmError(ErrorCode.validation_error) from exc


def _session_dto(row: SessionRun) -> dto.SessionRunDTO:
    try:
        return dto.SessionRunDTO(
            session_id=str(row.session_id),
            task_id=str(row.task_id),
            run_id=str(row.run_id),
            run_epoch=int_to_rev(row.run_epoch),
            parent_session_id=str(row.parent_session_id) if row.parent_session_id else None,
            root_task_id=str(row.root_task_id),
            role=Role(row.role),
            subrole=row.subrole,
            adapter=row.adapter or {},
            prompt_bundle_id=str(row.prompt_bundle_id) if row.prompt_bundle_id else None,
            prompt_bundle_revision=(
                int_to_rev(row.prompt_bundle_revision) if row.prompt_bundle_revision is not None else None
            ),
            started_at=format_time(row.started_at),
            finished_at=format_time(row.finished_at) if row.finished_at else None,
            outcome=ResultOutcome(row.outcome) if row.outcome else None,
            entry_count=row.entry_count,
            first_seq=int_to_rev(row.first_seq) if row.first_seq is not None else None,
            last_seq=int_to_rev(row.last_seq) if row.last_seq else None,
            entries_truncated=row.entries_truncated,
            transcript_artifact_id=(
                str(row.transcript_artifact_id) if row.transcript_artifact_id else None
            ),
            last_rollback_point_id=(
                str(row.last_rollback_point_id) if row.last_rollback_point_id else None
            ),
            retention_class=row.retention_class,
            created_at=format_time(row.created_at),
        )
    except ValidationError as exc:
        raise error_from_validation(exc) from exc


def _entry_dto(row: JournalEntry) -> dto.JournalEntryDTO:
    try:
        return dto.JournalEntryDTO(
            entry_id=str(row.entry_id),
            session_id=str(row.session_id),
            seq=int_to_rev(row.seq),
            kind=row.kind,
            occurred_at=format_time(row.occurred_at),
            actor_run_id=str(row.actor_run_id) if row.actor_run_id else None,
            operation_id=str(row.operation_id) if row.operation_id else None,
            attempt_id=str(row.attempt_id) if row.attempt_id else None,
            summary=row.summary,
            payload_artifact_id=(
                str(row.payload_artifact_id) if row.payload_artifact_id else None
            ),
            payload_digest=row.payload_digest,
            payload_bytes=row.payload_bytes,
            payload_truncated=row.payload_truncated,
            classification=row.classification,
            redaction_state=row.redaction_state,
            correlation_id=str(row.correlation_id),
        )
    except ValidationError as exc:
        raise error_from_validation(exc) from exc


async def _emit(
    session: AsyncSession,
    *,
    event_type: str,
    entity_type: str,
    entity_id: uuid.UUID,
    revision: int,
    correlation_id: uuid.UUID,
    task_id: uuid.UUID,
    run_id: uuid.UUID,
    payload: dict[str, Any],
) -> None:
    await events.emit(
        session,
        events.DomainEvent(
            event_type=event_type,
            entity_type=entity_type,
            entity_id=entity_id,
            entity_revision=revision,
            correlation_id=correlation_id,
            task_id=task_id,
            run_id=run_id,
            payload=payload,
        ),
    )


def _bundle_fields(bundle: dict[str, Any] | None) -> tuple[uuid.UUID | None, int | None]:
    if not bundle:
        return None, None
    raw_id = bundle.get("prompt_bundle_id", bundle.get("id"))
    raw_revision = bundle.get("prompt_bundle_revision", bundle.get("revision"))
    bundle_id = _uuid(raw_id) if raw_id is not None else None
    if raw_revision is None:
        revision = None
    elif isinstance(raw_revision, bool):
        raise SwarmError(ErrorCode.validation_error)
    else:
        try:
            revision = int(raw_revision)
        except (TypeError, ValueError) as exc:
            raise SwarmError(ErrorCode.validation_error) from exc
        if revision < 0:
            raise SwarmError(ErrorCode.validation_error)
    return bundle_id, revision


async def create_session_run(
    session: AsyncSession,
    *,
    task_id: uuid.UUID,
    run_id: uuid.UUID,
    parent_session_id: uuid.UUID | None = None,
    subrole: str | None = None,
    adapter: dict[str, Any] | None = None,
    prompt_bundle_id: uuid.UUID | None = None,
    prompt_bundle_revision: int | None = None,
) -> dto.SessionRunDTO:
    """Создаёт отдельную сессию для agent_run; родитель задаётся сервером."""
    task = await session.get(Task, task_id)
    run = await session.get(AgentRun, run_id)
    if task is None or run is None or run.task_id != task_id:
        raise SwarmError(ErrorCode.not_found)

    existing = (
        await session.execute(select(SessionRun).where(SessionRun.run_id == run_id))
    ).scalar_one_or_none()
    if existing is not None:
        if existing.task_id != task_id or existing.parent_session_id != parent_session_id:
            raise SwarmError(ErrorCode.state_conflict)
        return _session_dto(existing)

    parent = None
    if parent_session_id is not None:
        parent = await session.get(SessionRun, parent_session_id)
        if parent is None or parent.root_task_id != task.root_id:
            raise SwarmError(ErrorCode.not_found)

    stored_adapter = adapter if adapter is not None else (run.adapter or {})
    if not isinstance(stored_adapter, dict):
        raise SwarmError(ErrorCode.validation_error)
    inferred_bundle_id, inferred_bundle_revision = _bundle_fields(run.prompt_bundle)
    bundle_id = prompt_bundle_id or inferred_bundle_id
    bundle_revision = (
        prompt_bundle_revision if prompt_bundle_revision is not None else inferred_bundle_revision
    )
    _no_secrets(adapter=stored_adapter)

    row = SessionRun(
        session_id=uuid.uuid4(),
        task_id=task_id,
        root_task_id=task.root_id,
        run_id=run_id,
        run_epoch=run.run_epoch,
        parent_session_id=parent_session_id,
        role=task.role,
        subrole=subrole,
        adapter=stored_adapter,
        prompt_bundle_id=bundle_id,
        prompt_bundle_revision=bundle_revision,
        retention_class="pinned",
    )
    session.add(row)
    await session.flush()
    await _emit(
        session,
        event_type="journal.session_started",
        entity_type="session_run",
        entity_id=row.session_id,
        revision=1,
        correlation_id=uuid.uuid4(),
        task_id=task_id,
        run_id=run_id,
        payload={"parent_session_id": str(parent_session_id) if parent_session_id else None},
    )
    return _session_dto(row)


def _payload_for_scan(payload: Any) -> tuple[Any, bytes]:
    if isinstance(payload, bytes):
        try:
            return payload.decode("utf-8"), payload
        except UnicodeDecodeError as exc:
            raise SwarmError(ErrorCode.validation_error) from exc
    try:
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise SwarmError(ErrorCode.validation_error) from exc
    return payload, encoded


async def append_entry(
    session: AsyncSession,
    session_id: uuid.UUID,
    *,
    kind: str,
    summary: str,
    correlation_id: uuid.UUID,
    actor_run_id: uuid.UUID | None = None,
    operation_id: uuid.UUID | None = None,
    attempt_id: uuid.UUID | None = None,
    payload_artifact_id: uuid.UUID | None = None,
    payload_digest: str | None = None,
    payload_bytes: int | None = None,
    payload_truncated: bool = False,
    classification: str = "model_safe",
    redaction_state: Literal["none", "partial", "full"] = "none",
    payload: Any | None = None,
) -> dto.JournalEntryDTO:
    """Добавляет entry и выдаёт seq под row lock счётчика до commit вызывающей стороны."""
    try:
        request = dto.JournalEntryCreateDTO(
            kind=kind,
            summary=summary,
            correlation_id=str(correlation_id),
            actor_run_id=str(actor_run_id) if actor_run_id else None,
            operation_id=str(operation_id) if operation_id else None,
            attempt_id=str(attempt_id) if attempt_id else None,
            payload_artifact_id=str(payload_artifact_id) if payload_artifact_id else None,
            payload_digest=payload_digest,
            payload_bytes=payload_bytes,
            payload_truncated=payload_truncated,
            classification=classification,
            redaction_state=redaction_state,
        )
    except ValidationError as exc:
        raise error_from_validation(exc) from exc

    payload_scan: Any = payload
    encoded_payload: bytes | None = None
    if payload is not None:
        payload_scan, encoded_payload = _payload_for_scan(payload)
    _no_secrets(summary=request.summary, payload=payload_scan)
    _guard(assert_summary_size, summary=request.summary)
    if payload is not None:
        if len(encoded_payload or b"") > 4096 and request.payload_artifact_id is None:
            raise SwarmError(ErrorCode.payload_too_large)
        if request.payload_artifact_id is None:
            raise SwarmError(ErrorCode.validation_error)
        actual_bytes = len(encoded_payload or b"")
        if request.payload_bytes is not None and request.payload_bytes < actual_bytes:
            raise SwarmError(ErrorCode.validation_error)
        if not request.payload_truncated and request.payload_bytes not in (None, actual_bytes):
            raise SwarmError(ErrorCode.validation_error)
        if request.payload_digest is not None and not request.payload_truncated:
            actual_digest = "sha256:" + hashlib.sha256(encoded_payload or b"").hexdigest()
            if request.payload_digest != actual_digest:
                raise SwarmError(ErrorCode.validation_error)
        if request.payload_bytes is None:
            payload_bytes = actual_bytes
        if request.payload_digest is None:
            payload_digest = "sha256:" + hashlib.sha256(encoded_payload or b"").hexdigest()
        if request.payload_bytes is None or request.payload_digest is None:
            request = request.model_copy(
                update={
                    "payload_bytes": payload_bytes,
                    "payload_digest": payload_digest,
                }
            )

    _guard(
        assert_truncation_metadata,
        entries_truncated=False,
        payload_truncated=request.payload_truncated,
        entry_count=1,
        first_seq=1,
        last_seq=1,
        payload_artifact_id=request.payload_artifact_id,
        payload_digest=request.payload_digest,
        payload_bytes=request.payload_bytes,
    )

    row = (
        await session.execute(
            select(SessionRun)
            .where(SessionRun.session_id == session_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    if request.actor_run_id is not None:
        _guard(
            assert_can_read_session,
            owner=False,
            actor_run_id=_uuid(request.actor_run_id),
            session_run_id=row.run_id,
        )

    next_seq = row.last_seq + 1
    row.entry_count += 1
    row.first_seq = row.first_seq or next_seq
    row.last_seq = next_seq
    _guard(
        assert_truncation_metadata,
        entries_truncated=row.entries_truncated,
        payload_truncated=request.payload_truncated,
        entry_count=row.entry_count,
        first_seq=row.first_seq,
        last_seq=row.last_seq,
        payload_artifact_id=_uuid(request.payload_artifact_id),
        payload_digest=request.payload_digest,
        payload_bytes=request.payload_bytes,
    )
    if request.redaction_state != "none" and request.classification == "model_safe":
        classification = "secret_redacted"
    else:
        classification = request.classification

    entry = JournalEntry(
        entry_id=uuid.uuid4(),
        session_id=session_id,
        seq=next_seq,
        kind=request.kind,
        actor_run_id=_uuid(request.actor_run_id),
        operation_id=_uuid(request.operation_id),
        attempt_id=_uuid(request.attempt_id),
        summary=request.summary,
        payload_artifact_id=_uuid(request.payload_artifact_id),
        payload_digest=request.payload_digest,
        payload_bytes=request.payload_bytes,
        payload_truncated=request.payload_truncated,
        classification=classification,
        redaction_state=request.redaction_state,
        correlation_id=_uuid(request.correlation_id),
    )
    session.add(entry)
    await session.flush()
    await _emit(
        session,
        event_type="journal.entry_appended",
        entity_type="journal_entry",
        entity_id=entry.entry_id,
        revision=next_seq,
        correlation_id=entry.correlation_id,
        task_id=row.task_id,
        run_id=row.run_id,
        payload={"session_id": str(session_id), "seq": next_seq, "kind": entry.kind},
    )
    return _entry_dto(entry)


async def append_correction(
    session: AsyncSession,
    session_id: uuid.UUID,
    original_entry_id: uuid.UUID,
    *,
    summary: str,
    actor_run_id: uuid.UUID | None = None,
) -> dto.JournalEntryDTO:
    """Исправляет запись только новым `error` с её прежним correlation_id."""
    original = (
        await session.execute(
            select(JournalEntry).where(
                JournalEntry.entry_id == original_entry_id,
                JournalEntry.session_id == session_id,
            )
        )
    ).scalar_one_or_none()
    if original is None:
        raise SwarmError(ErrorCode.not_found)
    return await append_entry(
        session,
        session_id,
        kind="error",
        summary=summary,
        correlation_id=original.correlation_id,
        actor_run_id=actor_run_id,
    )


async def _authorized_session(
    session: AsyncSession,
    session_id: uuid.UUID,
    *,
    principal_kind: Literal["owner", "run"],
    principal_run_id: uuid.UUID | None,
    capabilities: Iterable[str],
    lock_for_export: bool = False,
) -> SessionRun:
    if principal_kind not in {"owner", "run"}:
        raise SwarmError(ErrorCode.forbidden)
    if principal_kind == "run" and "journal.read" not in frozenset(capabilities):
        raise SwarmError(ErrorCode.forbidden)
    if lock_for_export:
        row = (
            await session.execute(
                select(SessionRun)
                .where(SessionRun.session_id == session_id)
                .with_for_update(read=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
    else:
        row = await session.get(SessionRun, session_id)
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    if principal_kind == "run":
        _guard(
            assert_can_read_session,
            owner=False,
            actor_run_id=principal_run_id,
            session_run_id=row.run_id,
        )
    return row


async def list_entries(
    session: AsyncSession,
    session_id: uuid.UUID,
    *,
    after_seq: int = 0,
    limit: int = 100,
    principal_kind: Literal["owner", "run"] = "owner",
    principal_run_id: uuid.UUID | None = None,
    capabilities: Iterable[str] = (),
) -> dto.JournalPageDTO:
    """Читает страницу до 200 entries; агенту нужен `journal.read` своего run."""
    if after_seq < 0 or not 1 <= limit <= 200:
        raise SwarmError(ErrorCode.validation_error)
    row = await _authorized_session(
        session,
        session_id,
        principal_kind=principal_kind,
        principal_run_id=principal_run_id,
        capabilities=capabilities,
    )
    found = list(
        (
            await session.execute(
                select(JournalEntry)
                .where(JournalEntry.session_id == session_id, JournalEntry.seq > after_seq)
                .order_by(JournalEntry.seq)
                .limit(limit + 1)
            )
        ).scalars()
    )
    has_more = len(found) > limit
    visible = found[:limit]
    entries = [_entry_dto(entry) for entry in visible]
    next_seq = int_to_rev(visible[-1].seq) if has_more and visible else None
    return dto.JournalPageDTO(
        session=_session_dto(row),
        entries=entries,
        after_seq=int_to_rev(after_seq),
        next_after_seq=next_seq,
        first_seq=int_to_rev(row.first_seq) if row.first_seq is not None else None,
        last_seq=int_to_rev(row.last_seq) if row.last_seq else None,
        entries_truncated=row.entries_truncated,
    )


async def list_sessions_by_task(
    session: AsyncSession, task_id: uuid.UUID
) -> list[dto.SessionRunDTO]:
    """Возвращает run корневой задачи и всех её дочерних задач."""
    rows = list(
        (
            await session.execute(
                select(SessionRun)
                .where(or_(SessionRun.root_task_id == task_id, SessionRun.task_id == task_id))
                .order_by(SessionRun.started_at, SessionRun.session_id)
            )
        ).scalars()
    )
    return [_session_dto(row) for row in rows]


async def list_incomplete_sessions(
    session: AsyncSession, *, task_id: uuid.UUID | None = None
) -> list[dto.SessionRunDTO]:
    """Незавершённые или потерянные run остаются видимыми с null outcome/finished_at."""
    stmt = select(SessionRun).where(SessionRun.finished_at.is_(None))
    if task_id is not None:
        stmt = stmt.where(or_(SessionRun.root_task_id == task_id, SessionRun.task_id == task_id))
    rows = list((await session.execute(stmt.order_by(SessionRun.started_at))).scalars())
    return [_session_dto(row) for row in rows]


def journal_export_approval_target(
    session_id: uuid.UUID, target_revision: int
) -> approvals.ActionTarget:
    """Строит C05 target для экспорта неизменившейся версии журнала."""
    if isinstance(target_revision, bool) or not isinstance(target_revision, int) or target_revision < 0:
        raise SwarmError(ErrorCode.validation_error)
    kind = ApprovalKind.journal_export
    payload = {"format": "wire-v0.2", "include_entries": True}
    return approvals.ActionTarget(
        action_kind=kind,
        target_id=session_id,
        target_revision=target_revision,
        payload_hash=approvals.hash_action(kind, session_id, target_revision, payload),
    )


async def export_session(
    session: AsyncSession,
    session_id: uuid.UUID,
    *,
    owner_id: uuid.UUID,
    approval_id: uuid.UUID | None,
    operation_id: uuid.UUID,
    principal_kind: Literal["owner", "run"] = "owner",
    principal_run_id: uuid.UUID | None = None,
    capabilities: Iterable[str] = (),
) -> dto.JournalExportDTO:
    """Экспорт доступен только владельцу после C05 `journal_export` approval."""
    if principal_kind != "owner":
        raise SwarmError(ErrorCode.forbidden)
    if approval_id is None:
        raise SwarmError(ErrorCode.approval_required)
    row = await _authorized_session(
        session,
        session_id,
        principal_kind=principal_kind,
        principal_run_id=principal_run_id,
        capabilities=capabilities,
        lock_for_export=True,
    )
    target = journal_export_approval_target(session_id, row.last_seq)
    await approvals.consume(
        session,
        owner_id=owner_id,
        approval_id=approval_id,
        target=target,
        operation_id=operation_id,
    )
    entries = list(
        (
            await session.execute(
                select(JournalEntry)
                .where(JournalEntry.session_id == session_id)
                .order_by(JournalEntry.seq)
            )
        ).scalars()
    )
    _no_secrets(
        adapter=row.adapter,
        summaries=[entry.summary for entry in entries],
    )
    try:
        return dto.JournalExportDTO(
            session=_session_dto(row), entries=[_entry_dto(entry) for entry in entries]
        )
    except ValidationError as exc:
        raise error_from_validation(exc) from exc


async def finish_session_from_task(
    session: AsyncSession, session_id: uuid.UUID
) -> dto.SessionRunDTO:
    """Берёт исход только из terminal C02 результата; crash сам не закрывает run."""
    row = (
        await session.execute(
            select(SessionRun)
            .where(SessionRun.session_id == session_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    if row.finished_at is not None:
        return _session_dto(row)
    task = await session.get(Task, row.task_id)
    if task is None or task.state not in TERMINAL_TASK_STATES or task.result_outcome is None:
        raise SwarmError(ErrorCode.state_conflict)
    try:
        row.outcome = ResultOutcome(task.result_outcome).value
    except ValueError as exc:
        raise SwarmError(ErrorCode.validation_error) from exc
    row.finished_at = func.now()
    await session.flush()
    await session.refresh(row, attribute_names=["finished_at"])
    blockers = await retention_blockers(session, session_id)
    row.retention_class = "pinned" if blockers else "standard"
    await _emit(
        session,
        event_type="journal.session_finished",
        entity_type="session_run",
        entity_id=row.session_id,
        revision=row.last_seq,
        correlation_id=uuid.uuid4(),
        task_id=row.task_id,
        run_id=row.run_id,
        payload={"outcome": row.outcome},
    )
    return _session_dto(row)


async def retention_blockers(
    session: AsyncSession, session_id: uuid.UUID
) -> tuple[str, ...]:
    """Причины, запрещающие перевод сессии в удаляемый `standard` retention."""
    row = await session.get(SessionRun, session_id)
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    blockers: set[str] = set()
    task = await session.get(Task, row.task_id)
    if task is None or task.state not in TERMINAL_TASK_STATES:
        blockers.add("task_nonterminal")
    if row.finished_at is None:
        blockers.add("session_active")
    active_child = await session.scalar(
        select(func.count(SessionRun.session_id)).where(
            SessionRun.parent_session_id == row.session_id,
            SessionRun.finished_at.is_(None),
        )
    )
    if active_child:
        blockers.add("active_child_session")
    run = await session.get(AgentRun, row.run_id)
    if run is None or run.status not in TERMINAL_RUNS:
        blockers.add("run_nonterminal")
    unresolved = await session.scalar(
        select(func.count(ExternalOperation.operation_id)).where(
            or_(
                ExternalOperation.task_id == row.task_id,
                ExternalOperation.origin_run_id == row.run_id,
            ),
            ExternalOperation.state.in_(UNRESOLVED_OPERATIONS),
        )
    )
    if unresolved:
        blockers.add("unresolved_operation")
    point_count = await session.scalar(
        select(func.count(RollbackPoint.rollback_point_id)).where(
            or_(RollbackPoint.task_id == row.task_id, RollbackPoint.run_id == row.run_id),
            RollbackPoint.state.in_(("capturing", "ready")),
        )
    )
    if point_count:
        blockers.add("rollback_point")
    return tuple(sorted(blockers))
