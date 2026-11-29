"""Проекция событий harness в общий журнал (B3): стабильные ID, дедупликация, персистентный курсор переподключения.

Источник истины — `session_runs`/`journal_entries` (C20); `harness_events` лишь упорядочивает их по корню дерева задач и хранит
уникальный источник (run_id, source, source_seq). Курсор `stream_id` выдаётся под замком строки `harness_streams` и растёт в
порядке COMMIT: событие с меньшим курсором не может появиться позже уже прочитанного большего. Несколько попыток и события детей —
один поток корня. Ошибки — короткие коды `SwarmError`.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.core import AgentRun, Task
from swarmdeck.core.models.harness_control import HarnessEvent, HarnessStream
from swarmdeck.core.models.journal import JournalEntry
from swarmdeck.services import harness_context, journal, tasks
from swarmdeck.wire.errors import ErrorCode, SwarmError

KIND = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
SOURCES = ("runtime", "server")
SUMMARY_MAX = 1000
PAGE_MAX = 500
_NS = uuid.UUID("7f0b3c1e-2d54-5a86-9b1e-0c3d7a9e4b21")


@dataclass(frozen=True)
class Projected:
    stream_id: int
    event_id: uuid.UUID
    created: bool


@dataclass(frozen=True)
class EventPage:
    items: list[dict[str, Any]]
    next_cursor: int
    last_id: int
    low_watermark: int
    has_more: bool


def event_id_of(run_id: uuid.UUID, source: str, source_seq: int) -> uuid.UUID:
    return uuid.uuid5(_NS, f"{run_id}:{source}:{source_seq}")


async def _stream_locked(session: AsyncSession, root: Task) -> HarnessStream:
    await session.execute(pg_insert(HarnessStream).values(
        root_task_id=root.id, owner_id=root.created_by, last_id=0, low_watermark=0).on_conflict_do_nothing())
    return await session.scalar(select(HarnessStream).where(HarnessStream.root_task_id == root.id)
                                .execution_options(populate_existing=True).with_for_update())


async def project(session: AsyncSession, *, run_id: uuid.UUID, kind: str, summary: str, source: str = "runtime",
                  source_seq: int | None = None) -> Projected:
    """Записать событие запуска в журнал и поток корня. Повтор того же (run, source, source_seq) возвращает прежнее событие.

    `source_seq=None` — серверное событие: номер выдаётся под замком потока (следующий для этого run и источника)."""
    if source not in SOURCES or not isinstance(kind, str) or not KIND.match(kind) or not isinstance(summary, str):
        raise SwarmError(ErrorCode.validation_error)
    if source_seq is not None and (type(source_seq) is not int or source_seq < 1):
        raise SwarmError(ErrorCode.validation_error)
    run = await session.get(AgentRun, run_id)
    task = None if run is None else await session.get(Task, run.task_id)
    root = None if task is None else await session.get(Task, task.root_id)
    if run is None or task is None or root is None:
        raise SwarmError(ErrorCode.not_found)
    # Порядок замков общий с cancel/pause/ACK: задачи → запуск → поток. Здесь строки задач и запуска берутся «для ключа»
    # (FK вставляемых строк всё равно их так блокирует), иначе вставка под замком потока ждала бы cancel, а cancel — поток.
    await session.execute(select(Task.id).where(Task.id.in_({root.id, task.id})).order_by(Task.id).with_for_update(key_share=True))
    await session.execute(select(AgentRun.run_id).where(AgentRun.run_id == run_id).with_for_update(key_share=True))
    stream = await _stream_locked(session, root)
    if source_seq is not None:
        row = await session.scalar(select(HarnessEvent).where(
            HarnessEvent.run_id == run_id, HarnessEvent.source == source, HarnessEvent.source_seq == source_seq))
        if row is not None:
            return Projected(row.stream_id, row.event_id, False)
    else:
        top = await session.scalar(select(func.max(HarnessEvent.source_seq)).where(
            HarnessEvent.run_id == run_id, HarnessEvent.source == source))
        source_seq = (top or 0) + 1
    created = await journal.create_session_run(session, task_id=task.id, run_id=run_id)
    event_id = event_id_of(run_id, source, source_seq)
    entry = await journal.append_entry(
        session, uuid.UUID(created.session_id), kind=kind, summary=summary[:SUMMARY_MAX], correlation_id=event_id)
    stream.last_id += 1
    session.add(HarnessEvent(
        root_task_id=root.id, stream_id=stream.last_id, event_id=event_id, task_id=task.id, run_id=run_id, source=source,
        source_seq=source_seq, session_id=uuid.UUID(created.session_id), entry_id=uuid.UUID(entry.entry_id), kind=kind))
    await session.flush()
    return Projected(stream.last_id, event_id, True)


async def note_control(session: AsyncSession, task: Task, kind: str, summary: str, *, run_id: uuid.UUID | None = None) -> None:
    """Серверное событие управления (cancel/pause/resume) в поток harness-задачи; нет запуска или не harness — ничего."""
    if not harness_context.is_harness(task.params):
        return
    if run_id is None:
        run_id = await session.scalar(select(AgentRun.run_id).where(AgentRun.task_id == task.id)
                                      .order_by(AgentRun.attempt_no.desc()).limit(1))
    if run_id is not None:
        await project(session, run_id=run_id, kind=kind, summary=summary, source="server")


async def read(session: AsyncSession, *, owner_id: uuid.UUID, task_id: uuid.UUID, after: int | None = None,
               limit: int = 200) -> EventPage:
    """События поддерева задачи после курсора. Курсор ниже водяного знака или впереди потока — `cursor_expired`."""
    task = await tasks.require_owner(session, task_id, owner_id)
    if type(limit) is not int or not 1 <= limit <= PAGE_MAX:
        raise SwarmError(ErrorCode.validation_error)
    if after is not None and (type(after) is not int or after < 0):
        raise SwarmError(ErrorCode.validation_error)
    stream = await session.scalar(select(HarnessStream).where(HarnessStream.root_task_id == task.root_id)
                                  .execution_options(populate_existing=True))
    last_id, low = (0, 0) if stream is None else (stream.last_id, stream.low_watermark)
    if after is not None and (after < low or after > last_id):
        raise SwarmError(ErrorCode.cursor_expired, current_revision=str(last_id))
    start = low if after is None else after
    ids = await tasks._subtree_ids(session, task.id)
    rows = (await session.execute(
        select(HarnessEvent, JournalEntry).join(JournalEntry, JournalEntry.entry_id == HarnessEvent.entry_id)
        .where(HarnessEvent.root_task_id == task.root_id, HarnessEvent.stream_id > start, HarnessEvent.task_id.in_(ids))
        .order_by(HarnessEvent.stream_id).limit(limit + 1))).all()
    page = rows[:limit]
    items = [{"cursor": str(e.stream_id), "event_id": str(e.event_id), "task_id": str(e.task_id), "run_id": str(e.run_id),
              "source": e.source, "source_seq": e.source_seq, "seq": j.seq, "kind": e.kind, "summary": j.summary,
              "at": e.occurred_at.isoformat()} for e, j in page]
    # Все события потока до last_id уже закоммичены: если страница не полная, курсор безопасно идёт до last_id
    # (чужие поддеревья пропускаются, повторное чтение их не пересматривает).
    nxt = int(items[-1]["cursor"]) if items else start
    if len(rows) <= limit:
        nxt = max(nxt, last_id)
    return EventPage(items, nxt, last_id, low, len(rows) > limit)


async def advance_watermark(session: AsyncSession, root_task_id: uuid.UUID, low: int) -> int:
    """Объявить курсоры ниже `low` недоступными (retention). Только вперёд и не дальше `last_id`."""
    stream = await session.scalar(select(HarnessStream).where(HarnessStream.root_task_id == root_task_id)
                                  .with_for_update().execution_options(populate_existing=True))
    if stream is None or type(low) is not int or low < stream.low_watermark or low > stream.last_id:
        raise SwarmError(ErrorCode.validation_error)
    stream.low_watermark = low
    await session.flush()
    return low
