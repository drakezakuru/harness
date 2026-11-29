"""Общий журнал harness-событий и раздельные доказательства steer (B3): курсор, проекция, delivered/applied."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, Text, UniqueConstraint, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base


class HarnessStream(Base):
    __tablename__ = "harness_streams"

    root_task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"), primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    last_id: Mapped[int] = mapped_column(BigInteger, server_default="0")
    low_watermark: Mapped[int] = mapped_column(BigInteger, server_default="0")


class HarnessEvent(Base):
    __tablename__ = "harness_events"
    __table_args__ = (UniqueConstraint("run_id", "source", "source_seq", name="uq_harness_events_source"),)

    root_task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("harness_streams.root_task_id"), primary_key=True)
    stream_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    event_id: Mapped[uuid.UUID] = mapped_column(Uuid, unique=True)
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"))
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_runs.run_id"))
    source: Mapped[str] = mapped_column(Text)
    source_seq: Mapped[int] = mapped_column(BigInteger)
    session_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("session_runs.session_id"))
    entry_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("journal_entries.entry_id"))
    kind: Mapped[str] = mapped_column(Text)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class HarnessOverrideEvidence(Base):
    __tablename__ = "harness_override_evidence"

    override_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("task_overrides.id"), primary_key=True)
    phase: Mapped[str] = mapped_column(Text, primary_key=True)
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"))
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_runs.run_id"), primary_key=True)
    attempt_no: Mapped[int] = mapped_column(Integer)
    run_epoch: Mapped[int] = mapped_column(BigInteger)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
