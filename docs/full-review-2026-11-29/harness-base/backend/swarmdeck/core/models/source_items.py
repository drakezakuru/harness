"""Таблицы FIND-02: курсоры источников и принятые элементы."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, Text, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base

_NOW = func.now()


class SourceCursorRow(Base):
    __tablename__ = "source_cursors"

    source_ref: Mapped[str] = mapped_column(Text, primary_key=True)
    source_type: Mapped[str] = mapped_column(Text)
    cursor: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default=text("'active'"))
    not_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class SourceItemRow(Base):
    __tablename__ = "source_items"

    item_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    source_ref: Mapped[str] = mapped_column(ForeignKey("source_cursors.source_ref"))
    remote_item_id: Mapped[str | None] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    artifact_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("artifacts.artifact_id"))
    # Что показать владельцу. Раньше в строке были только id и хеш, и лента отдавала
    # источник пустым: «10390341» — не материал. NULL — метаданных сканер не дал.
    title: Mapped[str | None] = mapped_column(Text)
    url: Mapped[str | None] = mapped_column(Text)
    excerpt: Mapped[str | None] = mapped_column(Text)
    parse_version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    last_changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
