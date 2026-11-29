"""FIND-07: учёт попыток claim — одна логическая попытка на находку; секретов и сырых ответов сайта здесь нет."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    ARRAY,
    BigInteger,
    CheckConstraint,
    DateTime,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base

CLAIM_STATES = ("planned", "waiting_owner", "submitted", "unknown", "succeeded", "failed", "refused", "skipped")
CLAIM_ROUTES = ("auto", "owner_only", "refused")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class ClaimAttempt(Base):
    __tablename__ = "claim_attempts"
    __table_args__ = (
        UniqueConstraint("owner_id", "finding_id", name="uq_claim_attempts_finding"),  # повторный callback не создаёт вторую попытку
        CheckConstraint(_in("state", CLAIM_STATES), name="state"),
        CheckConstraint(_in("route", CLAIM_ROUTES), name="route"),
    )
    claim_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    finding_id: Mapped[uuid.UUID] = mapped_column(Uuid)  # без FK: карточки удаляются по сроку, учёт попыток остаётся
    state: Mapped[str] = mapped_column(Text, server_default=text("'planned'"))
    route: Mapped[str] = mapped_column(Text)
    reasons: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'::text[]"))
    task_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    proxy_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    consumable_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    note: Mapped[str | None] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
