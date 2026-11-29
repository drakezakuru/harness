"""Таблицы outbox C08: события и fenced доставки (DB-04)."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import ARRAY, BigInteger, DateTime, ForeignKey, Index, Integer, Text, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base

_NOW = text("now()")


class OutboxEvent(Base):
    __tablename__ = "outbox_events"

    event_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    event_type: Mapped[str] = mapped_column("type", Text)
    schema_version: Mapped[str] = mapped_column(Text)
    entity_type: Mapped[str] = mapped_column(Text)
    entity_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    entity_revision: Mapped[int] = mapped_column(BigInteger)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    payload_ref: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    artifact_ids: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(Uuid), server_default=text("'{}'"))
    correlation_id: Mapped[uuid.UUID] = mapped_column(Uuid)


class OutboxDelivery(Base):
    __tablename__ = "outbox_deliveries"
    __table_args__ = (
        Index(
            "ix_outbox_deliveries_claim",
            "consumer",
            "available_at",
            "event_id",
            postgresql_where=text("state = 'pending'"),
        ),
        Index(
            "ix_outbox_deliveries_expired",
            "lease_expires_at",
            "event_id",
            "consumer",
            postgresql_where=text("state = 'inflight'"),
        ),
    )

    event_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("outbox_events.event_id", ondelete="CASCADE"), primary_key=True
    )
    consumer: Mapped[str] = mapped_column(Text, primary_key=True)
    state: Mapped[str] = mapped_column(Text, server_default=text("'pending'"))
    attempt_no: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    lease_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    lease_epoch: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[str | None] = mapped_column(Text)
    remote_message_ref: Mapped[str | None] = mapped_column(Text)
