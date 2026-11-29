"""Таблицы C15: реестр участников СТОП, барьеры остановки и подтверждения."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import ARRAY, BigInteger, Boolean, DateTime, ForeignKey, Text, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base

_NOW = func.now()


class StopParticipant(Base):
    __tablename__ = "stop_participants"

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    required: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    configured: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class StopBarrier(Base):
    __tablename__ = "stop_barriers"

    barrier_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    stop_epoch: Mapped[int] = mapped_column(BigInteger)
    restore_epoch: Mapped[int] = mapped_column(BigInteger)
    reason: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    required_participants: Mapped[list[str]] = mapped_column(ARRAY(Text))
    system_hold_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    resumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StopAck(Base):
    __tablename__ = "stop_acks"

    barrier_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("stop_barriers.barrier_id"), primary_key=True
    )
    participant: Mapped[str] = mapped_column(Text, primary_key=True)
    stop_epoch: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(Text)
    pending_refs: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(Uuid), server_default=text("'{}'"))
    acknowledged_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
