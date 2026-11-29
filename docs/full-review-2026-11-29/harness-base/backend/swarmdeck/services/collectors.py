"""FIND-02: приём элементов источников (посты, строки списков) — курсор + хеш, идемпотентно и без потерь.

Правила:
* элемент — это удалённый id (пост) либо, если id нет, содержимое: повтор не создаёт дубль, а изменённое содержимое
  известного id НЕ теряется (`changed`, ревизия растёт) и отдаётся на повторный разбор;
* курсор и элементы пишутся одной транзакцией и сдвигаются проверкой «курсор не изменился» (CAS): сбой между вставкой и
  обновлением курсора откатывает всё, повтор не даёт дубль и не пропускает пост;
* чтение источника — ВНЕ транзакции; ридер только читает (у протокола нет методов отправки);
* FloodWait ставит паузу и не трогает курсор; нет или отозвана сессия — источник останавливается, остальные работают, никакого
  автологина: новая сессия или аккаунт подключается по решению владельца.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol

from pydantic import TypeAdapter
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.core.models.source_items import SourceCursorRow, SourceItemRow
from swarmdeck.services.common import database_errors, db_now, invalid
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError
from swarmdeck.wire.types import Digest

log = logging.getLogger("swarmdeck.collectors")

_DIGEST = TypeAdapter(Digest)
MAX_PAUSE = timedelta(hours=24)


class SourceStatus(StrEnum):
    active = "active"
    session_missing = "session_missing"
    session_revoked = "session_revoked"
    disabled = "disabled"


@dataclass(frozen=True)
class RawItem:
    content_hash: str
    remote_item_id: str | None = None
    published_at: datetime | None = None
    fetched_at: datetime | None = None
    artifact_id: uuid.UUID | None = None
    # Что показать владельцу: без заголовка и ссылки строка «10390341» в ленте бесполезна.
    title: str | None = None
    url: str | None = None
    excerpt: str | None = None


@dataclass(frozen=True)
class SourceState:
    source_ref: str
    source_type: str
    cursor: str | None
    status: SourceStatus
    not_before: datetime | None
    allowed: bool  # active и пауза закончилась


@dataclass
class CollectReport:
    new: list[uuid.UUID] = field(default_factory=list)
    changed: list[uuid.UUID] = field(default_factory=list)
    duplicates: int = 0
    cursor: str | None = None


class FloodWait(Exception):
    def __init__(self, seconds: int) -> None:
        super().__init__(f"flood wait {seconds}")
        self.seconds = seconds


class SessionMissing(Exception):
    """Сессии чтения нет (владелец её не выдал)."""


class SessionRevoked(Exception):
    """Сессия отозвана источником; нового входа и смены аккаунта ридер не делает."""


@dataclass(frozen=True)
class ReadResult:
    items: Sequence[RawItem]
    next_cursor: str | None


class Reader(Protocol):
    """Только чтение: отправки сообщений, вступления и контактов в протоколе нет."""

    async def read(self, source_ref: str, cursor: str | None) -> ReadResult: ...


# ---- состояние источника -------------------------------------------------------------------------------


def _state(row: SourceCursorRow, now: datetime) -> SourceState:
    status = SourceStatus(row.status)
    paused = row.not_before is not None and row.not_before > now
    return SourceState(
        row.source_ref, row.source_type, row.cursor, status, row.not_before,
        allowed=status is SourceStatus.active and not paused,
    )


async def _lock(session: AsyncSession, source_ref: str) -> SourceCursorRow:
    row = await session.scalar(
        select(SourceCursorRow).where(SourceCursorRow.source_ref == source_ref).execution_options(populate_existing=True).with_for_update()
    )
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return row


@database_errors
async def register_source(session: AsyncSession, source_ref: str, source_type: str) -> SourceState:
    """Идемпотентно заводит источник; повтор с другим типом — конфликт."""
    if source_type not in {"web", "telegram", "lolz"}:
        raise invalid()
    await session.execute(
        pg_insert(SourceCursorRow).values(source_ref=source_ref, source_type=source_type).on_conflict_do_nothing()
    )
    row = await _lock(session, source_ref)
    if row.source_type != source_type:
        raise SwarmError(ErrorCode.state_conflict)
    return _state(row, await db_now(session))


@database_errors
async def check_source(session: AsyncSession, source_ref: str) -> SourceState:
    row = await session.scalar(
        select(SourceCursorRow).where(SourceCursorRow.source_ref == source_ref).execution_options(populate_existing=True)
    )
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return _state(row, await db_now(session))


async def _set(session: AsyncSession, source_ref: str, **values) -> SourceState:
    row = await _lock(session, source_ref)
    now = await db_now(session)
    for key, value in values.items():
        setattr(row, key, value)
    row.revision += 1
    row.updated_at = now
    await session.flush()
    return _state(row, now)


@database_errors
async def pause_source(session: AsyncSession, source_ref: str, seconds: int) -> SourceState:
    """FloodWait/Retry-After: запросов до конца паузы нет; пауза только удлиняется, курсор не трогаем."""
    if type(seconds) is not int or not 1 <= seconds <= int(MAX_PAUSE.total_seconds()):
        raise invalid()
    row = await _lock(session, source_ref)
    until = (await db_now(session)) + timedelta(seconds=seconds)
    if row.not_before is None or row.not_before < until:
        return await _set(session, source_ref, not_before=until)
    return _state(row, await db_now(session))


@database_errors
async def mark_session(session: AsyncSession, source_ref: str, status: SourceStatus | str) -> SourceState:
    """Нет или отозвана сессия: источник останавливается (другие работают), курсор и элементы сохраняются."""
    try:
        chosen = SourceStatus(status)
    except ValueError as exc:
        raise invalid() from exc
    if chosen is SourceStatus.active:
        raise invalid()  # возобновление — только `reactivate_source` по действию владельца
    return await _set(session, source_ref, status=chosen.value)


@database_errors
async def reactivate_source(session: AsyncSession, source_ref: str) -> SourceState:
    """Владелец выдал сессию/включил источник: сбрасываем статус и паузу; курсор остаётся."""
    return await _set(session, source_ref, status=SourceStatus.active.value, not_before=None)


# ---- приём пачки ---------------------------------------------------------------------------------------


@database_errors
async def record_batch(
    session: AsyncSession,
    source_ref: str,
    items: Sequence[RawItem],
    *,
    expected_cursor: str | None,
    new_cursor: str | None,
) -> CollectReport:
    """Элементы и сдвиг курсора — одна транзакция. Курсор сменился с момента чтения — конфликт: перечитай с нового."""
    row = await _lock(session, source_ref)
    now = await db_now(session)
    if not _state(row, now).allowed:
        raise SwarmError(ErrorCode.state_conflict)
    if row.cursor != expected_cursor:
        raise SwarmError(ErrorCode.state_conflict, field_errors=[FieldError(field="cursor", code="moved")])
    for item in items:
        try:
            _DIGEST.validate_python(item.content_hash)
        except ValueError as exc:
            raise invalid() from exc
        if item.remote_item_id is not None and not item.remote_item_id.strip():
            raise invalid()

    report = CollectReport(cursor=new_cursor)
    seen_in_batch: set[tuple[str | None, str]] = set()
    for item in items:
        key = (item.remote_item_id, item.content_hash if item.remote_item_id is None else "")
        if key in seen_in_batch:
            report.duplicates += 1
            continue
        seen_in_batch.add(key)
        await _take(session, source_ref, item, now, report)
    row.cursor = new_cursor
    row.revision += 1
    row.updated_at = now
    await session.flush()
    return report


async def _take(session: AsyncSession, source_ref: str, item: RawItem, now: datetime, report: CollectReport) -> None:
    fetched = item.fetched_at or now
    if item.remote_item_id is not None:
        existing = await session.scalar(
            select(SourceItemRow)
            .where(SourceItemRow.source_ref == source_ref, SourceItemRow.remote_item_id == item.remote_item_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        )
    else:
        existing = await session.scalar(
            select(SourceItemRow)
            .where(
                SourceItemRow.source_ref == source_ref,
                SourceItemRow.remote_item_id.is_(None),
                SourceItemRow.content_hash == item.content_hash,
            )
            .with_for_update()
        )
    if existing is None:
        item_id = uuid.uuid4()
        inserted = await session.scalar(
            pg_insert(SourceItemRow)
            .values(
                item_id=item_id, source_ref=source_ref, remote_item_id=item.remote_item_id, content_hash=item.content_hash,
                published_at=item.published_at, fetched_at=fetched, artifact_id=item.artifact_id,
                title=item.title, url=item.url, excerpt=item.excerpt,
            )
            .on_conflict_do_nothing()
            .returning(SourceItemRow.item_id)
        )
        if inserted is not None:
            report.new.append(inserted)
        else:
            report.duplicates += 1  # параллельный приём успел раньше
        return
    if existing.content_hash == item.content_hash:
        report.duplicates += 1
        return
    existing.content_hash = item.content_hash  # изменение известного поста: не теряем, отдаём на повторный разбор
    existing.fetched_at = fetched
    existing.artifact_id = item.artifact_id or existing.artifact_id
    existing.title = item.title or existing.title
    existing.url = item.url or existing.url
    existing.excerpt = item.excerpt or existing.excerpt
    existing.revision += 1
    existing.last_changed_at = now
    await session.flush()
    report.changed.append(existing.item_id)


# ---- один проход ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CollectOutcome:
    kind: str  # collected | skipped | paused | session_missing | session_revoked | conflict
    report: CollectReport | None = None
    reason: str | None = None


async def collect_once(
    sessionmaker: async_sessionmaker[AsyncSession], source_ref: str, reader: Reader
) -> CollectOutcome:
    """Проверка → чтение (вне транзакции) → приём. Любая ошибка источника остаётся ошибкой этого источника."""
    async with transaction(sessionmaker) as session:
        state = await check_source(session, source_ref)
    if not state.allowed:
        return CollectOutcome("skipped", reason=state.status.value if state.status is not SourceStatus.active else "paused")
    try:
        result = await reader.read(source_ref, state.cursor)
    except FloodWait as wait:
        async with transaction(sessionmaker) as session:
            await pause_source(session, source_ref, min(wait.seconds, int(MAX_PAUSE.total_seconds())) or 1)
        return CollectOutcome("paused", reason="flood_wait")
    except SessionMissing:
        async with transaction(sessionmaker) as session:
            await mark_session(session, source_ref, SourceStatus.session_missing)
        return CollectOutcome("session_missing")
    except SessionRevoked:
        async with transaction(sessionmaker) as session:
            await mark_session(session, source_ref, SourceStatus.session_revoked)
        log.warning("источник %s: сессия отозвана; вход и смена аккаунта не выполняются", source_ref)
        return CollectOutcome("session_revoked")
    try:
        async with transaction(sessionmaker) as session:
            report = await record_batch(
                session, source_ref, result.items, expected_cursor=state.cursor, new_cursor=result.next_cursor
            )
    except SwarmError as exc:
        if exc.code is ErrorCode.state_conflict:
            return CollectOutcome("conflict", reason="cursor_moved_or_paused")
        raise
    return CollectOutcome("collected", report=report)
