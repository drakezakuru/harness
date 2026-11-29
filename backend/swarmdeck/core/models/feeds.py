"""C19: реестр источников информации и их записи (только чтение внешних площадок)."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base


class InfoFeed(Base):
    __tablename__ = "info_feeds"
    __table_args__ = (UniqueConstraint("platform", "url_or_handle"),)
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    platform: Mapped[str] = mapped_column(Text)
    url_or_handle: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    language: Mapped[str | None] = mapped_column(Text)
    country: Mapped[str | None] = mapped_column(Text)
    size_class: Mapped[str] = mapped_column(Text, server_default=text("'unknown'"))
    tags: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'"))
    notes: Mapped[str | None] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    health: Mapped[str] = mapped_column(Text, server_default=text("'unknown'"))
    health_detail: Mapped[str | None] = mapped_column(Text)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    telegram_registry_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("telegram_registry.id"))
    lolz_source_ref: Mapped[str | None] = mapped_column(Text)
    etag: Mapped[str | None] = mapped_column(Text)
    last_modified: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class FeedItemRow(Base):
    __tablename__ = "feed_items"
    __table_args__ = (UniqueConstraint("feed_id", "external_id"),)
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    feed_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("info_feeds.id"))
    external_id: Mapped[str] = mapped_column(Text)
    url: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
