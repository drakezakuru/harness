"""Темы форума lolz из любых разделов (канон 2026-10-15; тело — после редактора секретов)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, Text, UniqueConstraint, Uuid, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base


class LolzThread(Base):
    __tablename__ = "lolz_threads"
    __table_args__ = (UniqueConstraint("source_ref", "thread_id"),)
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    source_ref: Mapped[str] = mapped_column(Text)  # "lolz:<forum_id>"
    forum_id: Mapped[int] = mapped_column(BigInteger)
    thread_id: Mapped[int] = mapped_column(BigInteger)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    content_hash: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    metrics: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
