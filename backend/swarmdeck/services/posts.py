"""Черновики постов канала: создание, правка с проверкой HTML, одобрение/отклонение.

Одобрение ничего не отправляет: доставка идёт только через очередь Telegram и только при включённой
внешней отправке; иначе остаётся статус approved с пояснением.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select

from swarmdeck import telegram_html as th
from swarmdeck.core.models.posts import POST_SOURCES, PostDraft
from swarmdeck.wire.errors import ErrorCode, SwarmError

NOTE_SENDING_OFF = "внешняя отправка выключена"
NOTE_QUEUE = "одобрено; отправка только через очередь доставки Telegram с отдельным подтверждением"
LIST_LIMIT = 200


def _checked_html(html: str) -> str:
    try:
        return th.validate(html)
    except th.HtmlError as exc:
        raise SwarmError(ErrorCode.validation_error, "; ".join(exc.errors)[:1000]) from exc


def _now() -> datetime:
    return datetime.now(UTC)


def view(row: PostDraft, *, sending_enabled: bool) -> dict:
    res = th.check(row.html)
    return {
        "id": str(row.id),
        "channel_ref": str(row.channel_ref) if row.channel_ref else None,
        "title": row.title,
        "html": row.html,
        "source": row.source,
        "source_ref": row.source_ref,
        "status": row.status,
        "revision": row.revision,
        "note": row.note,
        "error": row.error,
        "visible_length": res.visible_length,
        "limit": res.limit,
        "errors": res.errors,
        "can_edit": row.status in ("draft", "approved", "failed"),
        "can_approve": row.status == "draft" and res.ok,
        "can_reject": row.status in ("draft", "approved"),
        "sending_enabled": sending_enabled,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "approved_at": row.approved_at.isoformat() if row.approved_at else None,
        "sent_at": row.sent_at.isoformat() if row.sent_at else None,
    }


async def create(
    session,
    owner_id,
    *,
    html: str,
    title: str = "",
    source: str = "manual",
    source_ref: str | None = None,
    channel_ref: uuid.UUID | None = None,
) -> PostDraft:
    if source not in POST_SOURCES:
        raise SwarmError(ErrorCode.validation_error, "неизвестный источник поста")
    row = PostDraft(
        id=uuid.uuid4(),
        owner_id=owner_id,
        channel_ref=channel_ref,
        title=title[:200],
        html=_checked_html(html),
        source=source,
        source_ref=(source_ref or None) and source_ref[:500],
        status="draft",
        revision=1,
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)
    return row


async def list_for(session, owner_id, status: str | None = None) -> list[PostDraft]:
    q = select(PostDraft).where(PostDraft.owner_id == owner_id)
    if status:
        q = q.where(PostDraft.status == status)
    return list(await session.scalars(q.order_by(PostDraft.updated_at.desc()).limit(LIST_LIMIT)))


async def get(session, owner_id, post_id: uuid.UUID, *, lock: bool = False) -> PostDraft:
    q = select(PostDraft).where(PostDraft.id == post_id, PostDraft.owner_id == owner_id)
    row = await session.scalar(q.with_for_update() if lock else q)
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return row


def _require_revision(row: PostDraft, expected: int) -> None:
    if row.revision != expected:
        raise SwarmError(ErrorCode.stale_revision, current_revision=str(row.revision))


async def edit(session, owner_id, post_id, *, html: str, expected_revision: int, title: str | None = None) -> PostDraft:
    row = await get(session, owner_id, post_id, lock=True)
    _require_revision(row, expected_revision)
    if row.status in ("sent", "rejected"):
        raise SwarmError(ErrorCode.state_conflict)
    row.html = _checked_html(html)
    if title is not None:
        row.title = title[:200]
    row.revision += 1
    # Любая правка снимает одобрение: уйти может только то, что владелец одобрил в этой редакции.
    row.status = "draft"
    row.note = row.error = row.approved_at = None
    row.updated_at = _now()
    await session.flush()
    return row


async def approve(session, owner_id, post_id, *, expected_revision: int, sending_enabled: bool) -> PostDraft:
    row = await get(session, owner_id, post_id, lock=True)
    _require_revision(row, expected_revision)
    if row.status != "draft":
        raise SwarmError(ErrorCode.state_conflict)
    _checked_html(row.html)
    row.status = "approved"
    row.approved_at = _now()
    row.note = NOTE_QUEUE if sending_enabled else NOTE_SENDING_OFF
    row.updated_at = row.approved_at
    row.revision += 1
    await session.flush()
    return row


async def reject(session, owner_id, post_id, *, expected_revision: int, reason: str | None = None) -> PostDraft:
    row = await get(session, owner_id, post_id, lock=True)
    _require_revision(row, expected_revision)
    if row.status not in ("draft", "approved"):
        raise SwarmError(ErrorCode.state_conflict)
    row.status = "rejected"
    row.note = (reason or "")[:500] or None
    row.updated_at = _now()
    row.revision += 1
    await session.flush()
    return row


async def mark_result(session, owner_id, post_id, *, sent: bool, error: str | None = None) -> PostDraft:
    """Итог доставки из очереди Telegram; только для одобренного поста."""
    row = await get(session, owner_id, post_id, lock=True)
    if row.status != "approved":
        raise SwarmError(ErrorCode.state_conflict)
    row.status = "sent" if sent else "failed"
    row.error = None if sent else (error or "ошибка доставки")[:500]
    row.sent_at = _now() if sent else None
    row.updated_at = _now()
    row.revision += 1
    await session.flush()
    return row
