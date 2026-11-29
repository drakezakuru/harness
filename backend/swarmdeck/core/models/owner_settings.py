"""Настройки владельца и append-only аудит."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    SmallInteger,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base


class OwnerSettingsRow(Base):
    __tablename__ = "owner_settings"
    __table_args__ = (
        CheckConstraint("singleton_id = 1", name="ck_owner_settings_singleton"),
        CheckConstraint("revision >= 1", name="ck_owner_settings_revision"),
        CheckConstraint("owner_utc_offset_minutes BETWEEN -720 AND 840", name="ck_owner_settings_utc_offset"),
        CheckConstraint("quiet_start_utc_minute IS NULL OR quiet_start_utc_minute BETWEEN 0 AND 1439", name="ck_owner_settings_quiet_start"),
        CheckConstraint("quiet_end_utc_minute IS NULL OR quiet_end_utc_minute BETWEEN 0 AND 1439", name="ck_owner_settings_quiet_end"),
        CheckConstraint("(quiet_start_utc_minute IS NULL) = (quiet_end_utc_minute IS NULL)", name="ck_owner_settings_quiet_pair"),
    )

    singleton_id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, server_default=text("1"))
    quiet_start_utc_minute: Mapped[int | None] = mapped_column(SmallInteger)
    quiet_end_utc_minute: Mapped[int | None] = mapped_column(SmallInteger)
    owner_utc_offset_minutes: Mapped[int] = mapped_column(SmallInteger, server_default=text("180"))
    digest_enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class FeatureSwitchesRow(Base):
    __tablename__ = "feature_switches"
    __table_args__ = (
        CheckConstraint("singleton_id = 1", name="ck_feature_switches_singleton"),
        CheckConstraint("jsonb_typeof(disabled) = 'array'", name="ck_feature_switches_disabled_array"),
        CheckConstraint("revision >= 1", name="ck_feature_switches_revision"),
    )

    singleton_id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, server_default=text("1"))
    disabled: Mapped[list] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ClaimTrustSettingsRow(Base):
    __tablename__ = "claim_trust_settings"
    __table_args__ = (
        CheckConstraint("singleton_id = 1", name="ck_claim_trust_settings_singleton"),
        CheckConstraint("mode IN ('auto', 'confirm')", name="ck_claim_trust_settings_mode"),
        CheckConstraint("revision >= 1", name="ck_claim_trust_settings_revision"),
    )

    singleton_id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, server_default=text("1"))
    mode: Mapped[str] = mapped_column(Text, server_default=text("'auto'"))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AuditLogLegacyRow(Base):
    """Старая таблица журнала, переименованная миграцией 0071 и закрытая на запись.

    Читается только ради истории; писатели идут в `roy_audit_log`. Read-only view
    `audit_log` поверх `roy_audit_log` модель не имеет — как `roy_jobs` (0068).
    """

    __tablename__ = "audit_log_legacy"

    audit_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    actor_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    action: Mapped[str] = mapped_column(Text)
    entity_type: Mapped[str] = mapped_column(Text)
    entity_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    before_state: Mapped[dict] = mapped_column(JSONB)
    after_state: Mapped[dict] = mapped_column(JSONB)
    revision: Mapped[int] = mapped_column(BigInteger)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    hash: Mapped[str | None] = mapped_column(Text)
    prev_hash: Mapped[str | None] = mapped_column(Text)


class OwnerUiStateRow(Base):
    """Выбранная владельцем сессия (шаг 2b): одна строка-синглтон.

    Пишет бот при открытии сессии; панель читает при входе в /chat без
    `?session=`. Не в `owner_settings`, чтобы не двигать `revision` настроек
    уведомлений (см. миграцию `0095_owner_ui_state`).
    """

    __tablename__ = "owner_ui_state"
    __table_args__ = (
        CheckConstraint("singleton_id = 1", name="ck_owner_ui_state_singleton"),
    )

    singleton_id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, server_default=text("1"))
    current_session_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("chat_sessions.id", ondelete="SET NULL")
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
