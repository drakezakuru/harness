"""Owner-scoped keyset reads over existing Chief tables."""

from __future__ import annotations

import base64
import binascii
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.royal import ChatMessage, ChatSession, SwarmPlan
from swarmdeck.wire.chat_history import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, ArchiveFilter
from swarmdeck.wire.errors import ErrorCode, SwarmError


def page_size(limit: int) -> int:
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE_SIZE:
        raise SwarmError(ErrorCode.validation_error)
    return limit


def encode_cursor(scope: str, at: datetime, row_id: uuid.UUID) -> str:
    raw = json.dumps([1, scope, at.isoformat(), str(row_id)], separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str, scope: str) -> tuple[datetime, uuid.UUID]:
    try:
        if not cursor or len(cursor) > 2048:
            raise ValueError
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        version, bound_scope, at, row_id = json.loads(raw)
        if type(version) is not int or version != 1 or bound_scope != scope:
            raise ValueError
        if not isinstance(at, str) or not isinstance(row_id, str):
            raise ValueError
        stamp = datetime.fromisoformat(at)
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError
        return stamp, uuid.UUID(row_id)
    except (ValueError, TypeError, binascii.Error, UnicodeError):
        raise SwarmError(ErrorCode.validation_error) from None


async def require_session(
    session: AsyncSession, owner: uuid.UUID, session_id: uuid.UUID, *, lock: bool = False,
) -> ChatSession:
    query = select(ChatSession).where(ChatSession.id == session_id, ChatSession.created_by == owner)
    if lock:
        query = query.with_for_update()
    row = await session.scalar(query)
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return row


async def require_plan(session: AsyncSession, owner: uuid.UUID, plan_id: uuid.UUID) -> SwarmPlan:
    row = await session.scalar(select(SwarmPlan).where(
        SwarmPlan.id == plan_id, SwarmPlan.created_by == owner,
    ).with_for_update())
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    # Shared templates create a new owner-owned plan without a conversation.
    if row.session_id is not None:
        await require_session(session, owner, row.session_id)
    return row


def session_view(row: ChatSession, activity: datetime) -> dict[str, Any]:
    return {
        "session_id": str(row.id), "title": row.title,
        "created_at": row.created_at.isoformat(),
        "archived_at": None if row.archived_at is None else row.archived_at.isoformat(),
        "latest_activity_at": activity.isoformat(),
        "mode": row.mode,
    }


async def list_sessions(
    session: AsyncSession, owner: uuid.UUID, *, limit: int = DEFAULT_PAGE_SIZE,
    cursor: str | None = None, archive: ArchiveFilter = "active",
) -> dict[str, Any]:
    page_size(limit)
    if archive not in ("active", "archived", "all"):
        raise SwarmError(ErrorCode.validation_error)
    latest = select(func.max(ChatMessage.created_at)).where(
        ChatMessage.session_id == ChatSession.id,
    ).correlate(ChatSession).scalar_subquery()
    activity = func.greatest(ChatSession.created_at, latest, ChatSession.archived_at)
    query = select(ChatSession, activity.label("activity")).where(ChatSession.created_by == owner)
    if archive != "all":
        query = query.where(ChatSession.archived_at.is_(None) if archive == "active" else ChatSession.archived_at.is_not(None))
    scope = f"sessions:{owner}:{archive}"
    if cursor is not None:
        at, row_id = decode_cursor(cursor, scope)
        query = query.where(tuple_(activity, ChatSession.id) < tuple_(at, row_id))
    rows = (await session.execute(query.order_by(activity.desc(), ChatSession.id.desc()).limit(limit + 1))).all()
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "sessions": [session_view(row, at) for row, at in rows], "more": more,
        "next_cursor": encode_cursor(scope, rows[-1][1], rows[-1][0].id) if more else None,
    }


async def message_rows(
    session: AsyncSession, owner: uuid.UUID, session_id: uuid.UUID, *,
    limit: int = DEFAULT_PAGE_SIZE, cursor: str | None = None,
) -> tuple[list[ChatMessage], bool, str | None]:
    page_size(limit)
    await require_session(session, owner, session_id)
    query = select(ChatMessage).where(ChatMessage.session_id == session_id)
    scope = f"messages:{owner}:{session_id}"
    if cursor is not None:
        at, row_id = decode_cursor(cursor, scope)
        query = query.where(tuple_(ChatMessage.created_at, ChatMessage.id) < tuple_(at, row_id))
    rows = list((await session.scalars(query.order_by(
        ChatMessage.created_at.desc(), ChatMessage.id.desc(),
    ).limit(limit + 1))).all())
    more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = encode_cursor(scope, rows[-1].created_at, rows[-1].id) if more else None
    return rows[::-1], more, next_cursor


AUTO_TITLE_LIMIT = 60


async def autotitle(session: AsyncSession, session_id: uuid.UUID, text: str) -> None:
    """Пустое название сессии — из первого сообщения владельца.

    Панель создаёт сессию без названия («Новая сессия»), и в списке они все
    выглядели как «Без названия» (замер 08.11.2026: 8 из 8). Заполняем при
    первой отправке; явно заданное название не трогаем.
    """
    row = await session.get(ChatSession, session_id, populate_existing=True)
    if row is None or (row.title or "").strip():
        return
    clean = " ".join(str(text or "").split())
    if clean:
        row.title = clean[:AUTO_TITLE_LIMIT]


async def update_session(
    session: AsyncSession, owner: uuid.UUID, session_id: uuid.UUID, *,
    title: str | None = None, archived: bool | None = None, mode: str | None = None,
) -> dict[str, Any]:
    row = await require_session(session, owner, session_id, lock=True)
    if title is not None:
        if len(title) > 200:
            raise SwarmError(ErrorCode.validation_error)
        row.title = title
    if archived is not None:
        row.archived_at = (row.archived_at or datetime.now(UTC)) if archived else None
    if mode is not None:
        from swarmdeck.services import session_guard

        row.mode = session_guard.validate_mode(mode)
        if row.mode != "full_access":
            await session_guard.remove_grants(session, session_id)
    await session.flush()
    latest = await session.scalar(select(func.max(ChatMessage.created_at)).where(ChatMessage.session_id == session_id))
    return session_view(row, max(x for x in (row.created_at, latest, row.archived_at) if x is not None))
