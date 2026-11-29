"""Реестр инструментов агентов: ключи API (поиск, веб-агент, соцсети) как управляемые из панели инструменты."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    PrimaryKeyConstraint,
    SmallInteger,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base


class ToolDefRow(Base):
    __tablename__ = "tool_defs"
    __table_args__ = (
        UniqueConstraint("name", name="ux_tool_defs_name"),
        CheckConstraint("name ~ '^[a-z0-9][a-z0-9_-]{1,39}$'", name="ck_tool_defs_name"),
        CheckConstraint("kind IN ('search', 'web_agent', 'social_api', 'other')", name="ck_tool_defs_kind"),
        CheckConstraint("adapter IN ('parallel_search', 'tinyfish', 'x_recent_search')", name="ck_tool_defs_adapter"),
        CheckConstraint("auth_scheme IN ('bearer', 'x_api_key')", name="ck_tool_defs_auth"),
        CheckConstraint("base_url LIKE 'https://%' AND length(base_url) <= 2048", name="ck_tool_defs_url"),
        CheckConstraint("price_per_call_usd IS NULL OR price_per_call_usd >= 0", name="ck_tool_defs_price"),
        CheckConstraint("NOT enabled OR credential_id IS NOT NULL", name="ck_tool_defs_enabled"),
        CheckConstraint("revision >= 1", name="ck_tool_defs_revision"),
        Index("ix_tool_defs_credential", "credential_id"),
    )

    tool_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    adapter: Mapped[str] = mapped_column(Text)
    base_url: Mapped[str] = mapped_column(Text)
    host: Mapped[str] = mapped_column(Text)
    auth_scheme: Mapped[str] = mapped_column(Text)
    credential_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), ForeignKey("credentials.credential_id"))
    price_per_call_usd: Mapped[Decimal | None] = mapped_column(Numeric(24, 12))
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ToolRoleAllowRow(Base):
    __tablename__ = "tool_role_allow"
    __table_args__ = (
        PrimaryKeyConstraint("tool_id", "role"),
        CheckConstraint("role ~ '^[a-z][a-z_-]{1,31}$'", name="ck_tool_role_allow_role"),
    )

    tool_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("tool_defs.tool_id", ondelete="CASCADE"))
    role: Mapped[str] = mapped_column(Text)


class ToolSettingsRow(Base):
    __tablename__ = "tool_settings"
    __table_args__ = (
        CheckConstraint("singleton_id = 1", name="ck_tool_settings_singleton"),
        CheckConstraint("search_provider IN ('searxng', 'parallel')", name="ck_tool_settings_provider"),
        CheckConstraint("revision >= 1", name="ck_tool_settings_revision"),
    )

    singleton_id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, server_default=text("1"))
    search_provider: Mapped[str] = mapped_column(Text, server_default=text("'searxng'"))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
