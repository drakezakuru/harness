"""DB-03: budget policies, serialized admissions, and attempt reservations."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Numeric, Text, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base

_NOW = func.now()


class BudgetPolicyRow(Base):
    __tablename__ = "budget_policies"

    scope: Mapped[str] = mapped_column(Text, primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    currency: Mapped[str] = mapped_column(Text, server_default=text("'USD'"))
    limit_amount: Mapped[Decimal | None] = mapped_column("limit", Numeric(24, 12))
    window_seconds: Mapped[int] = mapped_column(BigInteger)
    enabled: Mapped[bool] = mapped_column(Boolean)
    configured: Mapped[bool] = mapped_column(Boolean)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class BudgetLock(Base):
    __tablename__ = "budget_locks"

    scope: Mapped[str] = mapped_column(ForeignKey("budget_policies.scope"), primary_key=True)
    blocked: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    anomaly_event_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class BudgetReservation(Base):
    __tablename__ = "budget_reservations"

    reservation_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    attempt_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("operation_attempts.attempt_id"), unique=True
    )
    upper_bound_usd: Mapped[Decimal] = mapped_column(Numeric(24, 12))
    price_estimated: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)
    source_revision: Mapped[int] = mapped_column(BigInteger)
    price_revision: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(Text, server_default=text("'held'"))
    actual_cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(24, 12))
    settlement_event_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ReservationScope(Base):
    __tablename__ = "reservation_scopes"

    reservation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("budget_reservations.reservation_id"), primary_key=True
    )
    scope: Mapped[str] = mapped_column(ForeignKey("budget_policies.scope"), primary_key=True)
    policy_revision: Mapped[int] = mapped_column(BigInteger)
