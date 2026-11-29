"""Durable opt-in Telegram schedules, update inbox and owner reconciliation records."""
import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Text, Uuid, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base


class TelegramSchedule(Base):
    __tablename__ = "telegram_schedules"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(Text)
    subject_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("telegram_registry.id"))
    interval_seconds: Mapped[int] = mapped_column(BigInteger)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    next_due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_status: Mapped[str | None] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))


class TelegramScheduleRun(Base):
    __tablename__ = "telegram_schedule_runs"
    schedule_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("telegram_schedules.id"), primary_key=True)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    status: Mapped[str] = mapped_column(Text)
    task_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tasks.id"))


class TelegramInbox(Base):
    __tablename__ = "telegram_inbox"
    bot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("telegram_registry.id"), primary_key=True)
    update_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    payload: Mapped[dict] = mapped_column(JSONB)
    state: Mapped[str] = mapped_column(Text, server_default=text("'pending'"))
    task_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tasks.id"))


class TelegramReconciliation(Base):
    __tablename__ = "telegram_reconciliations"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    effect_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("telegram_effects.id"))
    outcome: Mapped[str] = mapped_column(Text)
    evidence_artifact_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("artifacts.artifact_id"))
    notes: Mapped[str] = mapped_column(Text)
    remote_message_ids: Mapped[list] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
