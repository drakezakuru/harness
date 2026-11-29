"""DB-03: append-only usage facts and their mutable effective projection."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base

_NOW = func.now()


class UsageEventKey(Base):
    __tablename__ = "usage_event_keys"

    event_key: Mapped[str] = mapped_column(Text, primary_key=True)
    event_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    event_time: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    payload_hash: Mapped[str] = mapped_column(Text)


class UsageEventRow(Base):
    __tablename__ = "usage_events"
    __table_args__ = (
        Index(
            "ux_usage_events_attempt_final",
            "attempt_id",
            unique=True,
            postgresql_where=text("entry_kind = 'attempt_final'"),
        ),
        Index("ux_usage_events_attempt_revision", "attempt_id", "accounting_revision", unique=True),
        Index("ix_usage_events_observed_at", "observed_at"),
    )

    event_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    event_key: Mapped[str] = mapped_column(Text, unique=True)
    schema_version: Mapped[str] = mapped_column(Text, server_default=text("'0.2'"))
    entry_kind: Mapped[str] = mapped_column(Text)
    accounting_revision: Mapped[int] = mapped_column(BigInteger)
    correction_of: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    attempt_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("operation_attempts.attempt_id"))
    operation_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("external_operations.operation_id"))
    task_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tasks.id"))
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("agent_runs.run_id"))
    credential_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    source_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    service: Mapped[str] = mapped_column(Text)
    account_ref: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(Text)
    agent_role: Mapped[str | None] = mapped_column(Text)
    purpose: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    paid: Mapped[bool | None] = mapped_column(Boolean)
    outcome: Mapped[str | None] = mapped_column(Text)
    sent: Mapped[str] = mapped_column(Text)
    tokens_in: Mapped[int | None] = mapped_column(BigInteger)
    tokens_out: Mapped[int | None] = mapped_column(BigInteger)
    cache_read_tokens: Mapped[int | None] = mapped_column(BigInteger)
    cache_write_tokens: Mapped[int | None] = mapped_column(BigInteger)
    credits_amount: Mapped[Decimal | None] = mapped_column(Numeric(24, 12))
    credits_unit: Mapped[str | None] = mapped_column(Text)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(24, 12))
    cost_basis: Mapped[str] = mapped_column(Text)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    incurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    source_revision: Mapped[int | None] = mapped_column(BigInteger)
    price_revision: Mapped[int | None] = mapped_column(BigInteger)
    meta: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))


class UsageSettlement(Base):
    __tablename__ = "usage_settlements"
    __table_args__ = (
        Index("ix_usage_settlements_occurred_at", "occurred_at"),
        Index("ix_usage_settlements_model_time", "model", "occurred_at"),
        Index("ix_usage_settlements_account_time", "account_ref", "occurred_at"),
    )

    attempt_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("operation_attempts.attempt_id"), primary_key=True
    )
    initial_event_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    latest_event_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    accounting_revision: Mapped[int] = mapped_column(BigInteger)
    effective_cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(24, 12))
    pending_liability_usd: Mapped[Decimal] = mapped_column(
        Numeric(24, 12), server_default=text("0")
    )
    invalidation_evidence_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    service: Mapped[str] = mapped_column(Text)
    source_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    credential_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    account_ref: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(Text)
    agent_role: Mapped[str | None] = mapped_column(Text)
    purpose: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    paid: Mapped[bool | None] = mapped_column(Boolean)
    outcome: Mapped[str | None] = mapped_column(Text)
    initial_sent: Mapped[str] = mapped_column(Text)
    tokens_in: Mapped[int | None] = mapped_column(BigInteger)
    tokens_out: Mapped[int | None] = mapped_column(BigInteger)
    cache_read_tokens: Mapped[int | None] = mapped_column(BigInteger)
    cache_write_tokens: Mapped[int | None] = mapped_column(BigInteger)
    credits_amount: Mapped[Decimal | None] = mapped_column(Numeric(24, 12))
    credits_unit: Mapped[str | None] = mapped_column(Text)
    cost_basis: Mapped[str] = mapped_column(Text)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    incurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    effective_cost_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
