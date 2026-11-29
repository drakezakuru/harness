"""Owner-scoped ordinary-task journal pages; no harness runtime dependency.

Journal seq is only ordered within a session. A task-bound vector cursor retains
all session positions, so late commits in an earlier run cannot be skipped by a
newer run's entries. Entry identity is the persisted C20 entry_id, not seq.
The wire cursor size bound is enforced explicitly rather than dropping history.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.core import AgentRun
from swarmdeck.core.models.journal import JournalEntry, SessionRun
from swarmdeck.services import tasks
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import INT64_MAX, decode_cursor, encode_cursor

PAGE_MAX = 500


def combine_cursor(journal_cursor: str | None, frame_cursor: str | None) -> str:
    value = [2, json.loads(decode_cursor(journal_cursor)) if journal_cursor else None,
             json.loads(decode_cursor(frame_cursor)) if frame_cursor else None]
    cursor = encode_cursor(json.dumps(value, separators=(",", ":")).encode())
    if len(cursor) > 2048:
        raise SwarmError(ErrorCode.cursor_expired)
    return cursor


def split_cursor(cursor: str | None) -> tuple[str | None, str | None]:
    if cursor is None:
        return None, None
    try:
        value = json.loads(decode_cursor(cursor))
        if not isinstance(value, list) or not value:
            raise ValueError("cursor")
        if type(value[0]) is int and value[0] == 1:
            return cursor, None  # old journal-only cursor; frames replay once
        if type(value[0]) is not int or value[0] != 2 or len(value) != 3:
            raise ValueError("cursor")
        return tuple(encode_cursor(json.dumps(v, separators=(",", ":")).encode()) if v is not None else None for v in value[1:])
    except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
        raise SwarmError(ErrorCode.validation_error) from exc


@dataclass(frozen=True)
class EventPage:
    items: list[dict[str, Any]]
    next_cursor: str
    has_more: bool


def _encode(task_id: uuid.UUID, positions: dict[uuid.UUID, int]) -> str:
    raw = json.dumps([1, task_id.hex, {sid.hex: seq for sid, seq in sorted(positions.items())}], separators=(",", ":"))
    cursor = encode_cursor(raw.encode())
    # Reserve room within the wire 2048 bound for the combined frame position.
    if len(cursor) > 1700:
        raise SwarmError(ErrorCode.cursor_expired)
    return cursor


def _decode(cursor: str | None, task_id: uuid.UUID) -> dict[uuid.UUID, int]:
    if cursor is None:
        return {}
    try:
        value = json.loads(decode_cursor(cursor))
        if not isinstance(value, list) or len(value) != 3:
            raise ValueError("cursor")
        version, task, positions = value
        if type(version) is not int or version != 1 or not isinstance(positions, dict):
            raise ValueError("cursor")
        if not isinstance(task, str) or uuid.UUID(hex=task) != task_id:
            raise ValueError("cursor")
        result = {}
        for sid, seq in positions.items():
            if type(seq) is not int or not 1 <= seq <= INT64_MAX:
                raise ValueError("cursor")
            ident = uuid.UUID(hex=sid)
            if ident in result:
                raise ValueError("cursor")
            result[ident] = seq
        return result
    except (ValueError, TypeError, AttributeError, UnicodeError, RecursionError) as exc:
        raise SwarmError(ErrorCode.validation_error) from exc


async def read(session: AsyncSession, *, owner_id: uuid.UUID, task_id: uuid.UUID,
               after: str | None = None, limit: int = 200) -> EventPage:
    # Check ownership before interpreting a cursor, including on every poll.
    await tasks.require_owner(session, task_id, owner_id)
    if type(limit) is not int or not 1 <= limit <= PAGE_MAX:
        raise SwarmError(ErrorCode.validation_error)
    positions = _decode(after, task_id)
    runs = (await session.execute(
        select(SessionRun, AgentRun.attempt_no)
        .join(AgentRun, AgentRun.run_id == SessionRun.run_id)
        .where(SessionRun.task_id == task_id)
        .order_by(AgentRun.attempt_no, SessionRun.session_id)
        .execution_options(populate_existing=True)
    )).all()
    available = {run.session_id: run for run, _ in runs}
    for sid, seq in positions.items():
        run = available.get(sid)
        if run is None or seq > run.last_seq:
            raise SwarmError(ErrorCode.cursor_expired)
    # Validate every known session before the first page, not just those fitting it.
    # In particular a terminal backlog cannot partially stream then silently lose
    # later sessions because their cursor positions exceed the wire size bound.
    _encode(task_id, {run.session_id: run.last_seq for run, _ in runs if run.last_seq})
    for run, _ in runs:
        start = positions.get(run.session_id, 0)
        if run.entries_truncated or (run.first_seq is not None and start < run.first_seq - 1):
            raise SwarmError(ErrorCode.cursor_expired, current_revision=str(run.last_seq))
    items = []
    has_more = False
    for run, attempt_no in runs:
        start = positions.get(run.session_id, 0)
        rows = (await session.scalars(
            select(JournalEntry).where(JournalEntry.session_id == run.session_id, JournalEntry.seq > start)
            .order_by(JournalEntry.seq).limit(limit - len(items) + 1)
        )).all()
        for entry in rows:
            if len(items) == limit:
                has_more = True
                break
            if entry.seq != start + 1:
                raise SwarmError(ErrorCode.cursor_expired, current_revision=str(run.last_seq))
            start = entry.seq
            positions[run.session_id] = entry.seq
            items.append({
                "cursor": _encode(task_id, positions), "event_id": str(entry.entry_id),
                "task_id": str(task_id), "session_id": str(run.session_id), "run_id": str(run.run_id),
                "run_epoch": str(run.run_epoch), "attempt_no": attempt_no,
                "attempt_id": str(entry.attempt_id) if entry.attempt_id else None,
                "actor_run_id": str(entry.actor_run_id) if entry.actor_run_id else None,
                "seq": entry.seq, "kind": entry.kind, "summary": entry.summary,
                "at": entry.occurred_at.isoformat(),
            })
        if has_more:
            break
        if start < run.last_seq:
            raise SwarmError(ErrorCode.cursor_expired, current_revision=str(run.last_seq))
    return EventPage(items, _encode(task_id, positions), has_more)
