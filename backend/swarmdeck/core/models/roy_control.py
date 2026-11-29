"""МАСТЕР-РОЙ, волна 1: узлы, спецификации задач, события, метрики и audit log.

`roy_jobs` — не таблица, а SQL-view над `tasks` + `roy_job_specs` (миграция 0068):
состояние задачи остаётся в `tasks`, спецификация роя — рядом 1:1.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    ARRAY,
    REAL,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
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


class RoyNode(Base):
    """Сервер роя. Токен узла хранится только как sha256-хеш."""

    __tablename__ = "roy_nodes"

    node_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    name: Mapped[str] = mapped_column(Text, unique=True)
    host: Mapped[str] = mapped_column(Text, server_default=text("''"))
    api_base: Mapped[str] = mapped_column(Text, server_default=text("''"))
    roles: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'"))
    max_agents: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    active_slots: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    # Плотный режим (L8-DENSE): ёмкость лёгких слотов, объявленная узлом в реестре
    # (0 — узел не принимает лёгкие задачи), и резерв, взятый в claim. Тяжёлые слоты —
    # max_agents/active_slots, они считают только задачи runtime='process'.
    max_light_agents: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    active_light_slots: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    draining: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    token_hash: Mapped[str] = mapped_column(Text)
    token_issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    health_failures: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    owner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    ssh_port: Mapped[int] = mapped_column(Integer, server_default=text("22"))
    ssh_user: Mapped[str] = mapped_column(Text, server_default=text("'root'"))
    ssh_key_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    ssh_key_nonce: Mapped[bytes | None] = mapped_column(LargeBinary)
    ssh_key_version: Mapped[int | None] = mapped_column(Integer)
    ssh_key_crypto_version: Mapped[str | None] = mapped_column(Text)
    ssh_key_mask: Mapped[str] = mapped_column(Text, server_default=text("''"))
    ssh_fingerprint: Mapped[str | None] = mapped_column(Text)
    node_token_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    node_token_nonce: Mapped[bytes | None] = mapped_column(LargeBinary)
    node_token_version: Mapped[int | None] = mapped_column(Integer)
    node_token_crypto_version: Mapped[str | None] = mapped_column(Text)
    approval_state: Mapped[str] = mapped_column(Text, server_default=text("'active'"))
    added_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RoyJobSpec(Base):
    """Спецификация задачи роя (1:1 к `tasks.task_id`)."""

    __tablename__ = "roy_job_specs"

    task_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True
    )
    wave_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    title: Mapped[str] = mapped_column(Text, server_default=text("''"))
    zone: Mapped[str] = mapped_column(Text, server_default=text("'swarmdeck'"))
    role: Mapped[str] = mapped_column(Text, server_default=text("'coder'"))
    # Требуемый рантайм: 'process' (тяжёлая, отдельный процесс) или 'in-process'
    # (лёгкая, внутри процесса воркера). Воркер обязан уважать требование.
    runtime: Mapped[str] = mapped_column(Text, server_default=text("'process'"))
    model: Mapped[str | None] = mapped_column(Text)
    bridge: Mapped[str | None] = mapped_column(Text)
    # numeric(24,12) — как в 0069: asyncpg приводит bind к типу модели, и numeric(12,2)
    # молча округлял лимит до копеек при записи, хотя БД хранит 12 знаков (MONEY_QUANT).
    budget_limit: Mapped[Decimal | None] = mapped_column(Numeric(24, 12))
    requires: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    node_pin: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("roy_nodes.node_id"))
    capabilities: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'"))
    idempotency_key: Mapped[str | None] = mapped_column(Text)
    lease_epoch: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    stop_epoch: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    retry_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    owner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    claimed_by_node_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("roy_nodes.node_id"))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class RoyAgentEvent(Base):
    """Append-only поток событий агента для живого монитора."""

    __tablename__ = "roy_agent_events"

    event_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"))
    node_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("roy_nodes.node_id"))
    kind: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    dedup_key: Mapped[str | None] = mapped_column(Text)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class RoyNodeMetrics(Base):
    """Замер нагрузки узла (RAM/CPU/диск/агенты)."""

    __tablename__ = "roy_node_metrics"

    metric_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    node_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("roy_nodes.node_id", ondelete="CASCADE")
    )
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    load1: Mapped[float] = mapped_column(REAL, server_default=text("0"))
    load5: Mapped[float] = mapped_column(REAL, server_default=text("0"))
    ram_free_mb: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    ram_total_mb: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    disk_free_gb: Mapped[float] = mapped_column(REAL, server_default=text("0"))
    agents_running: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    agents_max: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    cpu_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    owner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class RoyAuditLog(Base):
    """Append-only audit log с hash chain (подмена/удаление видны при проверке)."""

    __tablename__ = "roy_audit_log"

    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    actor_kind: Mapped[str] = mapped_column(Text)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    action: Mapped[str] = mapped_column(Text)
    target: Mapped[str] = mapped_column(Text, server_default=text("''"))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    prev_hash: Mapped[str] = mapped_column(Text)
    hash: Mapped[str] = mapped_column(Text, unique=True)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)

class RoyNodeSecrets(Base):
    """Секреты узла (миграция 0074): только шифротекст, зона и маска.

    Значения не расшифровываются на уровне модели; ключи — в `services/roy_node_secrets.py`.
    """

    __tablename__ = "roy_node_secrets"
    __table_args__ = (
        UniqueConstraint("node_id", "name", name="uq_roy_node_secrets_node_name"),
        CheckConstraint("zone ~ '^[a-z0-9][a-z0-9_-]{0,31}$'", name="ck_roy_node_secrets_zone"),
        CheckConstraint("name ~ '^[a-z0-9][a-z0-9._-]{0,63}$'", name="ck_roy_node_secrets_name"),
        CheckConstraint("octet_length(nonce) = 12", name="ck_roy_node_secrets_nonce"),
        CheckConstraint("key_version >= 1", name="ck_roy_node_secrets_key_version"),
        CheckConstraint("secret_version >= 1", name="ck_roy_node_secrets_secret_version"),
        CheckConstraint("revision >= 1", name="ck_roy_node_secrets_revision"),
        Index("ix_roy_node_secrets_node_zone", "node_id", "zone", "name"),
    )

    secret_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    node_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("roy_nodes.node_id", ondelete="CASCADE"))
    zone: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    nonce: Mapped[bytes] = mapped_column(LargeBinary)
    key_version: Mapped[int] = mapped_column(Integer)
    crypto_version: Mapped[str] = mapped_column(Text)
    secret_version: Mapped[int] = mapped_column(BigInteger)
    mask: Mapped[str] = mapped_column(Text, server_default=text("''"))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class RoyModelPrice(Base):
    """Цена модели владельца (миграция 0075): перекрывает базовую таблицу OpenRouter."""

    __tablename__ = "roy_model_prices"
    __table_args__ = (
        CheckConstraint("input_usd_per_mtok >= 0", name="ck_roy_model_prices_input"),
        CheckConstraint("output_usd_per_mtok >= 0", name="ck_roy_model_prices_output"),
    )

    model: Mapped[str] = mapped_column(Text, primary_key=True)
    input_usd_per_mtok: Mapped[Decimal] = mapped_column(Numeric(24, 12))
    output_usd_per_mtok: Mapped[Decimal] = mapped_column(Numeric(24, 12))
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("clock_timestamp()")
    )
