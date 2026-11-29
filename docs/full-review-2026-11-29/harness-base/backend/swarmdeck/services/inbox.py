"""Exact owner-scoped inbox, read in one PostgreSQL statement/snapshot.

All source rows are read without the legacy collectors' 50/100 row caps.
Deduplication and filtering precede both counts and cursor slicing. Cursors
are keyset positions, not historical snapshots: totals describe this read.
"""

from __future__ import annotations

import base64
import binascii
import uuid
from datetime import UTC, datetime

from pydantic import ValidationError
from sqlalchemy import func, literal, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.approvals import OwnerApproval
from swarmdeck.core.models.claims import ClaimAttempt
from swarmdeck.core.models.core import Task, TaskWait
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.inbox import (
    InboxAction,
    InboxAvailability,
    InboxChoice,
    InboxCounts,
    InboxDTO,
    InboxKind,
    InboxPage,
    InboxRecord,
    InboxReference,
    InboxTarget,
)


class _Cursor(InboxDTO):
    version: int
    owner: uuid.UUID
    kind: InboxKind | None
    created_at: datetime
    record_id: str


def _decode(cursor: str, owner: uuid.UUID, kind: InboxKind | None) -> _Cursor:
    try:
        if len(cursor) > 2048:
            raise ValueError()
        raw = base64.b64decode(cursor, altchars=b"-_", validate=True)
        result = _Cursor.model_validate_json(raw)
        if (result.version != 1 or result.owner != owner or result.kind != kind
                or result.created_at.tzinfo is None or not result.record_id):
            raise ValueError()
        return result
    except (ValueError, binascii.Error, ValidationError):
        raise SwarmError(ErrorCode.validation_error) from None


def _encode(owner: uuid.UUID, kind: InboxKind | None, record: InboxRecord) -> str:
    value = _Cursor(version=1, owner=owner, kind=kind, created_at=_key(record)[0], record_id=record.id)
    return base64.urlsafe_b64encode(value.model_dump_json().encode()).decode()


def _key(record: InboxRecord) -> tuple[datetime, str]:
    return record.created_at or datetime.min.replace(tzinfo=UTC), record.id


def _ref(source, source_id, state=None, revision=None) -> InboxReference:
    return InboxReference(source=source, source_id=str(source_id), state=state,
                          revision=None if revision is None else str(revision))


def _object(**fields):
    return func.jsonb_build_object(*[part for key, value in fields.items() for part in (key, value)])


async def list_inbox(
    session: AsyncSession, *, owner_id: uuid.UUID, kind: InboxKind | None = None,
    cursor: str | None = None, limit: int = 50,
) -> InboxPage:
    if not 1 <= limit <= 200:
        raise SwarmError(ErrorCode.validation_error)
    position = _decode(cursor, owner_id, kind) if cursor is not None else None
    # An active wait must belong to this task, including paused owner waits.
    questions = select(literal("question").label("source"), _object(
        task_id=Task.id, task_state=Task.state, revision=Task.revision, goal=Task.goal,
        wait_id=TaskWait.wait_id, question_id=TaskWait.question_id,
        question=TaskWait.question, choices=TaskWait.choices,
        created_at=TaskWait.created_at, updated_at=Task.updated_at,
    ).label("payload")).select_from(Task).join(TaskWait, (TaskWait.wait_id == Task.wait_id) & (TaskWait.task_id == Task.id)).where(
        Task.created_by == owner_id, Task.state.in_(("waiting", "paused")),
        TaskWait.reason == "owner", TaskWait.satisfied.is_(False),
        TaskWait.question_id.is_not(None),
    )
    approvals = select(literal("approval"), _object(
        approval_id=OwnerApproval.approval_id, revision=OwnerApproval.revision,
        state=OwnerApproval.status, action_kind=OwnerApproval.action_kind,
        target_type=OwnerApproval.target_type, target_id=OwnerApproval.target_id,
        target_revision=OwnerApproval.target_revision,
        created_at=OwnerApproval.created_at, updated_at=OwnerApproval.updated_at,
        expires_at=OwnerApproval.expires_at,
    )).where(OwnerApproval.owner_id == owner_id, OwnerApproval.status == "pending",
             OwnerApproval.expires_at > func.now())
    claims = select(literal("claim"), _object(
        claim_id=ClaimAttempt.claim_id, revision=ClaimAttempt.revision,
        state=ClaimAttempt.state, task_id=ClaimAttempt.task_id,
        finding_id=ClaimAttempt.finding_id, note=ClaimAttempt.note,
        owned_task_id=Task.id, task_state=Task.state, task_revision=Task.revision,
        created_at=ClaimAttempt.created_at, updated_at=ClaimAttempt.updated_at,
    )).select_from(ClaimAttempt).outerjoin(
        Task, (Task.id == ClaimAttempt.task_id) & (Task.created_by == owner_id),
    ).where(ClaimAttempt.owner_id == owner_id, ClaimAttempt.state == "waiting_owner")
    sources = union_all(questions, approvals, claims).subquery()
    # Window timestamp is from the same statement even when all sources are empty.
    rows = (await session.execute(select(sources.c.source, sources.c.payload, func.now())
                                  .select_from(select(literal(1)).subquery())
                                  .outerjoin(sources, literal(True)))).all()
    observed_at = rows[0][2]
    records: list[InboxRecord] = []
    by_task: dict[str, InboxRecord] = {}
    claim_rows = []
    for source, p, _ in rows:
        if source is None:
            continue
        if source == "claim":
            claim_rows.append(p)
            continue
        if source == "question":
            task_id, question_id = p["task_id"], p["question_id"]
            record = InboxRecord(
                id=f"question:{task_id}:{question_id}", kind="question",
                source=_ref("question", question_id, "open", None),
                context=[_ref("task", task_id, p["task_state"], p["revision"])],
                target=None,
                title=" ".join(p["goal"].split())[:200], text=p["question"] or "",
                choices=[InboxChoice(**choice) for choice in p["choices"] or []],
                created_at=p["created_at"], updated_at=p["updated_at"], expires_at=None,
                actions=[InboxAction(kind="open_context", label="Открыть вопрос", href=f"/tasks/{task_id}")],
            )
            by_task[task_id] = record
        else:
            approval_id = p["approval_id"]
            context = ([_ref("task", p["target_id"])] if p["target_type"] == "task" else [])
            record = InboxRecord(
                id=f"approval:{approval_id}", kind="approval",
                source=_ref("approval", approval_id, p["state"], p["revision"]), context=context,
                target=InboxTarget(type=p["target_type"], id=p["target_id"], revision=str(p["target_revision"])),
                title="Требуется согласование", text=p["action_kind"], choices=[],
                created_at=p["created_at"], updated_at=p["updated_at"], expires_at=p["expires_at"],
                actions=[InboxAction(kind="open_context", label="Открыть согласование",
                                     href=f"/approvals?approval_id={approval_id}")],
            )
        records.append(record)
    for p in claim_rows:
        ref = _ref("claim", p["claim_id"], p["state"], p["revision"])
        finding = _ref("finding", p["finding_id"])
        linked = by_task.get(p["task_id"])
        if linked is not None:
            linked.context.extend([ref, finding])
            continue
        context = [finding]
        if p["owned_task_id"] is not None:
            context.append(_ref("task", p["owned_task_id"], p["task_state"], p["task_revision"]))
        records.append(InboxRecord(
            id=f"claim:{p['claim_id']}", kind="claim_blocker", source=ref, context=context,
            target=None,
            title="Claim ждёт владельца", text=p["note"] or "", choices=[],
            created_at=p["created_at"], updated_at=p["updated_at"], expires_at=None,
            actions=[InboxAction(kind="open_context", label="Открыть контекст находки",
                                 href=f"/findings?finding_id={p['finding_id']}")],
        ))
    for record in records:
        record.context.sort(key=lambda ref: (ref.source, ref.source_id))
    filtered = sorted((r for r in records if kind is None or r.kind == kind), key=_key)
    counts = InboxCounts(**{k: sum(r.kind == k for r in filtered)
                            for k in ("question", "approval", "claim_blocker")})
    remaining = filtered if position is None else [r for r in filtered
                  if _key(r) > (position.created_at, position.record_id)]
    page = remaining[:limit]
    return InboxPage(
        items=page, total=len(filtered), counts=counts,
        next_cursor=_encode(owner_id, kind, page[-1]) if len(remaining) > limit else None,
        observed_at=observed_at,
        availability=[InboxAvailability(source=s, status="available", observed_at=observed_at)
                      for s in ("questions", "approvals", "claims")],
    )
