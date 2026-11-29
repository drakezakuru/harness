"""Планировщик согласованных jobs: расписания и журнал их запусков (ORCH-09)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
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

_NOW = func.now()


class SchedulerJobRow(Base):
    __tablename__ = "scheduler_jobs"
    __table_args__ = (CheckConstraint("revision >= 1", name="scheduler_jobs_revision"),)

    job_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    job_key: Mapped[str] = mapped_column(Text, unique=True)  # name или name:subject (например, профиль обхода)
    name: Mapped[str] = mapped_column(Text)
    subject: Mapped[str | None] = mapped_column(Text)
    schedule: Mapped[dict[str, Any]] = mapped_column(JSONB)
    enabled: Mapped[bool] = mapped_column(Boolean)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    last_due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))  # последний обработанный слот (или точка отсчёта)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class SchedulerRunRow(Base):
    __tablename__ = "scheduler_runs"
    __table_args__ = (
        UniqueConstraint("job_id", "schedule_revision", "due_at", name="uq_scheduler_runs_slot"),
        CheckConstraint("status IN ('claimed', 'succeeded', 'failed', 'unknown')", name="scheduler_runs_status"),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    job_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("scheduler_jobs.job_id"))
    schedule_revision: Mapped[int] = mapped_column(BigInteger)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(Text)
    detail: Mapped[str | None] = mapped_column(Text)
    claimed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
