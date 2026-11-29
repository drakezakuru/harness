"""Durable chat identity and product result; external effects live in C04/C06."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Text, Uuid, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base


class ConductorCommand(Base):
    __tablename__ = "conductor_commands"

    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    command_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    session_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("chat_sessions.id"))
    payload_hash: Mapped[str] = mapped_column(Text)
    input_message_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("chat_messages.id"))
    operation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("external_operations.operation_id"))
    attempt_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("operation_attempts.attempt_id"))
    confirm_mode: Mapped[str] = mapped_column(Text)
    messages: Mapped[list[dict[str, str]]] = mapped_column(JSONB)
    state: Mapped[str] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    source_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    raw_reply: Mapped[str | None] = mapped_column(Text)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
