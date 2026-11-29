"""Durable Telegram registry, assignments, broker, drafts and effect queue."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base


class TelegramRegistry(Base):
    __tablename__ = "telegram_registry"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(Text)
    label: Mapped[str] = mapped_column(Text)
    credential_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("credentials.credential_id"))
    parent_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("telegram_registry.id"))
    remote_id: Mapped[str | None] = mapped_column(Text)
    settings: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TelegramAssignment(Base):
    __tablename__ = "telegram_assignments"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"))
    bot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("telegram_registry.id"))
    targets: Mapped[list[str]] = mapped_column(JSONB)
    actions: Mapped[list[str]] = mapped_column(JSONB)
    revoked: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    stop_epoch: Mapped[int] = mapped_column(BigInteger)
    restore_epoch: Mapped[int] = mapped_column(BigInteger)


class TelegramBrokerLease(Base):
    __tablename__ = "telegram_broker_leases"
    credential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("credentials.credential_id"), primary_key=True
    )
    holder_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    epoch: Mapped[int] = mapped_column(BigInteger)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    stop_epoch: Mapped[int] = mapped_column(BigInteger)
    restore_epoch: Mapped[int] = mapped_column(BigInteger)


class TelegramDraft(Base):
    __tablename__ = "telegram_drafts"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    bot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("telegram_registry.id"))
    target_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("telegram_registry.id"))
    topic_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("telegram_registry.id"))
    task_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tasks.id"))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    rubric: Mapped[str] = mapped_column(Text)
    signature: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default=text("'draft'"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TelegramDraftVersion(Base):
    __tablename__ = "telegram_draft_versions"
    draft_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("telegram_drafts.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    body: Mapped[str] = mapped_column(Text)
    provenance: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    quality: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TelegramReview(Base):
    __tablename__ = "telegram_reviews"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    draft_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("telegram_drafts.id"))
    draft_revision: Mapped[int] = mapped_column(BigInteger)
    reviewer_task_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tasks.id"))
    verdict: Mapped[str] = mapped_column(Text)
    notes: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TelegramEffect(Base):
    __tablename__ = "telegram_effects"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    bot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("telegram_registry.id"))
    target_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("telegram_registry.id"))
    draft_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("telegram_drafts.id"))
    draft_revision: Mapped[int | None] = mapped_column(BigInteger)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    kind: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    binding: Mapped[dict[str, Any]] = mapped_column(JSONB)
    approval_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("owner_approvals.approval_id"), unique=True
    )
    state: Mapped[str] = mapped_column(Text, server_default=text("'preview'"))
    scheduled_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    remote_message_id: Mapped[str | None] = mapped_column(Text)
    stop_epoch: Mapped[int] = mapped_column(BigInteger)
    restore_epoch: Mapped[int] = mapped_column(BigInteger)
    broker_epoch: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TelegramMessage(Base):
    __tablename__ = "telegram_messages"
    __table_args__ = (UniqueConstraint("source_id", "remote_id"),)
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("telegram_registry.id"))
    remote_id: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    content_hash: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    metrics: Mapped[dict[str, Any]] = mapped_column(JSONB)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    observed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class TelegramMediaJob(Base):
    __tablename__ = "telegram_media_jobs"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    bot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("telegram_registry.id"))
    target_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("telegram_registry.id"))
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"))
    # Запуск, создавший задание: смена active_run_id у задачи не переносит его полномочие на новый запуск.
    origin_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    origin_run_epoch: Mapped[int | None] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(Text)
    prompt: Mapped[str] = mapped_column(Text)
    provider: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text, server_default=text("'queued'"))
    artifact_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    budget_reservation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    stop_epoch: Mapped[int] = mapped_column(BigInteger)
    restore_epoch: Mapped[int] = mapped_column(BigInteger)


class TelegramChatContext(Base):
    __tablename__ = "telegram_chat_context"
    bot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("telegram_registry.id"), primary_key=True)
    target_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("telegram_registry.id"), primary_key=True
    )
    messages: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    reply_times: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    # Обработанные remote_id живут отдельно от обрезаемого контекста: обрезка не делает сообщение новым.
    seen_ids: Mapped[list[int]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
