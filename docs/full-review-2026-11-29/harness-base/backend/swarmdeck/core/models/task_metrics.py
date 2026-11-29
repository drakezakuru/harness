"""L8-METRICS: метрики завершённой задачи (одна строка на задачу, пишется при терминальном переходе).

Строка появляется и для успешных, и для проваленных/отменённых задач — иначе агрегаты страдали бы
выжившим bias. Неизвестные токены/цена остаются NULL (`cost_known=false`), а не выдуманным нулём.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base

_NOW = func.now()


class TaskMetricsRow(Base):
    __tablename__ = "task_metrics"
    __table_args__ = (
        CheckConstraint("mode IN ('single','multi')", name="ck_task_metrics_mode"),
        CheckConstraint("state IN ('done','failed','cancelled')", name="ck_task_metrics_state"),
        CheckConstraint("steps >= 0", name="ck_task_metrics_steps"),
        CheckConstraint("retries >= 0", name="ck_task_metrics_retries"),
        CheckConstraint("usage_calls >= 0", name="ck_task_metrics_usage_calls"),
        CheckConstraint("children >= 0", name="ck_task_metrics_children"),
        CheckConstraint("wall_clock_sec >= 0", name="ck_task_metrics_wall"),
        CheckConstraint("coordination_sec >= 0", name="ck_task_metrics_coordination"),
        CheckConstraint("artifact_bytes >= 0", name="ck_task_metrics_artifact_bytes"),
        Index("ix_task_metrics_class_time", "task_class", "recorded_at"),
        Index("ix_task_metrics_model_time", "model", "recorded_at"),
        Index("ix_task_metrics_class_mode", "task_class", "mode"),
    )

    task_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("tasks.id"), primary_key=True)
    task_class: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(Text)
    mode: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text)
    outcome: Mapped[str | None] = mapped_column(Text)
    first_attempt: Mapped[bool] = mapped_column(Boolean)
    retries: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    steps: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    tokens_in: Mapped[int | None] = mapped_column(BigInteger)
    tokens_out: Mapped[int | None] = mapped_column(BigInteger)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(24, 12))
    cost_known: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    usage_calls: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    wall_clock_sec: Mapped[float] = mapped_column(Float)
    coordination_sec: Mapped[float] = mapped_column(Float)
    artifact_bytes: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    children: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
