"""Черновики постов канала в формате Telegram HTML: draft → approved → sent/failed; сами не публикуются."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index, Text, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base

POST_STATUSES = ("draft", "approved", "rejected", "sent", "failed")
POST_SOURCES = ("agent", "competitor", "manual")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class PostDraft(Base):
    __tablename__ = "post_drafts"
    __table_args__ = (
        CheckConstraint(_in("status", POST_STATUSES), name="status"),
        CheckConstraint(_in("source", POST_SOURCES), name="source"),
        CheckConstraint("length(html) BETWEEN 1 AND 20000", name="html_size"),
        Index("ix_post_drafts_owner_updated", "owner_id", "updated_at"),
    )
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    # Канал в реестре Telegram; без FK, чтобы черновик жил независимо от настройки бота.
    channel_ref: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    title: Mapped[str] = mapped_column(Text, server_default=text("''"))
    html: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text, server_default=text("'manual'"))
    source_ref: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default=text("'draft'"))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    note: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
