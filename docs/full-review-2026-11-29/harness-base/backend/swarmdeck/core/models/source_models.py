"""Модели источника для шлюза: пределы выхода, платность и подтверждённая бесплатность (→ B29, B30)."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    Text,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base


class SourceModelRow(Base):
    __tablename__ = "source_models"
    __table_args__ = (
        CheckConstraint("alias ~ '^[A-Za-z0-9][A-Za-z0-9._:/+-]{0,127}$'", name="alias"),
        CheckConstraint("char_length(upstream_model) BETWEEN 1 AND 200", name="upstream"),
        CheckConstraint(
            "max_output_cap > 0 AND default_max_output > 0 AND default_max_output <= max_output_cap",
            name="output",
        ),
        CheckConstraint("fixed_fee_usd >= 0", name="fee"),
        CheckConstraint("context_limit IS NULL OR context_limit > 0", name="context"),
        CheckConstraint("NOT (paid AND free_confirmed)", name="free"),
    )

    source_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("sources.source_id"), primary_key=True
    )
    alias: Mapped[str] = mapped_column(Text, primary_key=True)
    upstream_model: Mapped[str] = mapped_column(Text, nullable=False)
    max_output_cap: Mapped[int] = mapped_column(Integer, nullable=False)
    default_max_output: Mapped[int] = mapped_column(Integer, nullable=False)
    enforces_max_tokens: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    paid: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    free_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    fixed_fee_usd: Mapped[Decimal] = mapped_column(Numeric(24, 12), nullable=False, default=Decimal(0))
    context_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    def __repr__(self) -> str:
        return f"SourceModelRow(source_id={self.source_id!r}, alias={self.alias!r})"
