"""Результат прогона harness (B1): неизменяемая строка на AgentRun, отдельная от входной ревизии."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    LargeBinary,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base


class HarnessResult(Base):
    __tablename__ = "harness_results"

    result_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    node_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("roy_nodes.node_id", ondelete="RESTRICT"))
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"))
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_runs.run_id"), unique=True)
    input_revision: Mapped[str] = mapped_column(Text)
    input_digest: Mapped[str] = mapped_column(Text)
    result_digest: Mapped[str] = mapped_column(Text)
    result_manifest: Mapped[bytes] = mapped_column(LargeBinary)
    deleted: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    files_count: Mapped[int] = mapped_column(Integer)
    total_bytes: Mapped[int] = mapped_column(BigInteger)
    remote_path: Mapped[str] = mapped_column(Text)
    publication_marker: Mapped[str] = mapped_column(Text)
    evidence: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    tokens_in: Mapped[int] = mapped_column(BigInteger, default=0, server_default=text("0"))
    tokens_out: Mapped[int] = mapped_column(BigInteger, default=0, server_default=text("0"))
    unknown_usage: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    usd: Mapped[float | None] = mapped_column(Float, default=None)
    elapsed_s: Mapped[float] = mapped_column(Float, default=0.0, server_default=text("0.0"))
    model_profile: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
