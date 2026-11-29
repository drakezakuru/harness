"""Настройки модели агента по роли и важности задачи."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Integer, SmallInteger, Uuid, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base


class AgentModelSettingsRow(Base):
    __tablename__ = "agent_model_settings"
    __table_args__ = (
        CheckConstraint("singleton_id = 1", name="singleton"),
        CheckConstraint("jsonb_typeof(overrides) = 'object'", name="overrides_object"),
        CheckConstraint("revision >= 1", name="revision"),
    )

    singleton_id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, server_default=text("1"))
    overrides: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("1"))
    updated_by: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))


class AgentLimitSettingsRow(Base):
    __tablename__ = "agent_limit_settings"
    __table_args__ = (
        CheckConstraint("singleton_id = 1", name="singleton"),
        CheckConstraint("max_steps IS NULL OR max_steps BETWEEN 10 AND 5000", name="steps"),
        CheckConstraint("max_tokens IS NULL OR max_tokens BETWEEN 256 AND 32768", name="tokens"),
        CheckConstraint("revision >= 1", name="revision"),
    )

    singleton_id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, server_default=text("1"))
    max_steps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("1"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
