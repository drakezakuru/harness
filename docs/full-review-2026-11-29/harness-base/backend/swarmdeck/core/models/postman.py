"""Почтальон: очередь исходящего TG (`postman_messages`).

Одна строка = одно сообщение владельцу: источник (sentinel/overseer/uptime/budget/…),
приоритет, инцидентность (инциденты не глушатся тихими часами, ПД-2), текст, кнопки,
ключ дедупа и состояние отправки. Отправку выполняет бот из очереди.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, Text, Uuid, func
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base

_NOW = func.now()


class PostmanMessage(Base):
    __tablename__ = "postman_messages"

    message_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    source: Mapped[str] = mapped_column(Text)
    priority: Mapped[str] = mapped_column(Text)
    incident: Mapped[bool] = mapped_column(Boolean)
    text: Mapped[str] = mapped_column(Text)
    buttons: Mapped[list] = mapped_column(JSONB, server_default=sql_text("'[]'::jsonb"))
    dedupe_key: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=sql_text("clock_timestamp()"))
    not_before: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=sql_text("clock_timestamp()"))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_ref: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, server_default=sql_text("0"))
    last_error: Mapped[str | None] = mapped_column(Text)
