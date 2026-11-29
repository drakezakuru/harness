"""МАСТЕР-РОЙ, интеграция волн (миграция 0069): флаги, настройки, экономика, телеметрия.

Модели описывают только таблицы миграции 0069; они нужны, чтобы ORM и схема БД
не расходились. Секреты узла лежат в `roy_nodes` только шифротекстом.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    REAL,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    SmallInteger,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base

_NOW = func.now()


class RoyFeatureFlags(Base):
    """Флаги экранов панели; revision — для оптимистичной блокировки."""

    __tablename__ = "roy_feature_flags"

    screen: Mapped[str] = mapped_column(Text, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class RoySettings(Base):
    """Единственная строка настроек роя (singleton_id = 1)."""

    __tablename__ = "roy_settings"

    singleton_id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, server_default=text("1"))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    budget_limit_usd: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default=text("100"))
    budget_window_hours: Mapped[int] = mapped_column(Integer, server_default=text("24"))
    max_agents: Mapped[int | None] = mapped_column(Integer)
    max_agents_hard_cap: Mapped[int] = mapped_column(Integer, server_default=text("3"))
    ram_min_free_mb: Mapped[int] = mapped_column(Integer, server_default=text("2048"))
    cpu_max_load1: Mapped[float] = mapped_column(REAL, server_default=text("3.0"))
    disk_min_free_gb: Mapped[float] = mapped_column(REAL, server_default=text("20"))
    models: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    storage_hot_days: Mapped[int] = mapped_column(Integer, server_default=text("30"))
    archive_enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    home_retention_days: Mapped[int] = mapped_column(Integer, server_default=text("7"))
    log_max_mb: Mapped[int] = mapped_column(Integer, server_default=text("100"))
    log_files: Mapped[int] = mapped_column(Integer, server_default=text("3"))
    telemetry_enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    telemetry_endpoint: Mapped[str | None] = mapped_column(Text)
    role_permissions: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    owner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class RoyAgentControls(Base):
    """Пауза конкретного агента из реестра."""

    __tablename__ = "roy_agent_controls"

    agent_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("agent_registry.agent_id", ondelete="CASCADE"), primary_key=True
    )
    paused: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class RoyControlState(Base):
    """Глобальный маркер read-only для панели и пульта."""

    __tablename__ = "roy_control_state"

    singleton_id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, server_default=text("1"))
    read_only: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    reason: Mapped[str | None] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class RoyEconomySettings(Base):
    """Дневной лимит расхода на владельца."""

    __tablename__ = "roy_economy_settings"

    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    daily_limit_usd: Mapped[Decimal] = mapped_column(Numeric(24, 12), server_default=text("100"))
    window_hours: Mapped[int] = mapped_column(Integer, server_default=text("24"))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    # Потолок на платные инструменты (Parallel, TinyFish, X): NULL — без потолка.
    tools_daily_limit_usd: Mapped[Decimal | None] = mapped_column(Numeric(24, 12))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )


class RoyUsageLedger(Base):
    """Журнал расхода токенов/денег; ключ (source, event_key) защищает от повторов."""

    __tablename__ = "roy_usage_ledger"
    __table_args__ = (UniqueConstraint("source", "event_key", name="uq_roy_usage_ledger_event"),)

    ledger_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    job_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    wave_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    source: Mapped[str] = mapped_column(Text)
    event_key: Mapped[str] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(Text)
    agent: Mapped[str | None] = mapped_column(Text)
    tokens_in: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    tokens_out: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    cache_read: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    cache_write: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(24, 12))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
    # Режим «мышления» вызова: отдельной колонкой, а не в event_key — event_key остаётся
    # ключом идемпотентности (source, event_key), иначе повторный разбор схлопнул бы записи.
    reasoning: Mapped[str | None] = mapped_column(Text)


class RoyTelemetrySettings(Base):
    """Opt-in телеметрия: согласие владельца и адрес приёмника."""

    __tablename__ = "roy_telemetry_settings"

    singleton_id: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    consent_version: Mapped[str | None] = mapped_column(Text)
    consented_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    endpoint: Mapped[str | None] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class RoyTelemetrySpool(Base):
    """Очередь отправки телеметрии с повторами."""

    __tablename__ = "roy_telemetry_spool"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    kind: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)