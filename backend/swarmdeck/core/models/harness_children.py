"""Долговечные дети harness (B2): соответствие spawn-ключа настоящей задаче и квитанции доставки результата."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, Text, UniqueConstraint, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base


class HarnessChild(Base):
    __tablename__ = "harness_children"
    __table_args__ = (UniqueConstraint("root_task_id", "parent_task_id", "spawn_key", name="uq_harness_children_spawn"),)

    child_task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"), primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    root_task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"))
    parent_task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"))
    spawn_key: Mapped[str] = mapped_column(Text)
    parent_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_runs.run_id"))
    parent_attempt_no: Mapped[int] = mapped_column(Integer)
    child_request_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    role: Mapped[str] = mapped_column(Text)
    goal: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class HarnessChildDelivery(Base):
    __tablename__ = "harness_child_deliveries"

    child_task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("harness_children.child_task_id"), primary_key=True)
    child_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_runs.run_id"), primary_key=True)
    parent_task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"))
    parent_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_runs.run_id"))
    attempt_no: Mapped[int] = mapped_column(Integer)
    outcome: Mapped[str] = mapped_column(Text)
    delivered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
