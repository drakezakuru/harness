"""Переводчик (translator): глоссарий терминов (`translation_terms`).

Пара «термин = перевод» на владельца и пару языков (ru/en/zh); пополняется из принятых
переводов (секция «ТЕРМИНЫ:» ответа модели). Повтор термина обновляет перевод
(ON CONFLICT DO UPDATE), термин можно удалить — отсюда права рабочей роли
SELECT, INSERT, UPDATE, DELETE (миграция 0066; таблица в `RUNTIME_DELETE_ALLOWED` доктора).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Text, Uuid
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base


class TranslationTerm(Base):
    __tablename__ = "translation_terms"

    term_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    src_lang: Mapped[str] = mapped_column(Text)
    dst_lang: Mapped[str] = mapped_column(Text)
    src_term: Mapped[str] = mapped_column(Text)
    dst_term: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=sql_text("clock_timestamp()"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=sql_text("clock_timestamp()"))
