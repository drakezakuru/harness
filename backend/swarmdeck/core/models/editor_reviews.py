"""Редактор (editor): журнал вердиктов вычитки черновиков (`editor_reviews`).

Одна строка — один вердикт по ревизии черновика: pass/rework + замечания jsonb
(коды и формулировки, без значений секретов — B7). Append-only: сервис пишет и читает,
записи не меняет (права рабочей роли — SELECT, INSERT; миграция 0066).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Text, Uuid
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base


class EditorReview(Base):
    __tablename__ = "editor_reviews"

    review_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    post_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("post_drafts.id", ondelete="CASCADE"))
    post_revision: Mapped[int] = mapped_column(BigInteger)
    verdict: Mapped[str] = mapped_column(Text)
    issues: Mapped[list] = mapped_column(JSONB, server_default=sql_text("'[]'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=sql_text("clock_timestamp()"))
