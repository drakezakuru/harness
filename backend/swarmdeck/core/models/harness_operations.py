"""Операции harness на сервере (A3): worker, проверочные пресеты, cleanup. Строка = одна команда владельца.

`queued` — команда принята, эффекта ещё нет; `running` — исполнитель держит lease; `completed/failed` — итог с доказательствами
(наблюдённое состояние службы, exit status, ссылки на stdout/stderr); `unknown` — исход не установлен (сверка по наблюдению).
Неизменяемость идентичности и терминальных состояний обеспечивают триггеры 0086.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, Text, Uuid, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base

_NOW = func.now()

OPERATION_KINDS = (
    "worker.start", "worker.stop", "worker.restart",
    "check.pytest", "check.typecheck", "check.test", "check.build", "check.git-status", "check.git-diff",
    "cleanup.preview", "cleanup.execute",
)
OPERATION_STATES = ("queued", "running", "completed", "failed", "unknown")
OPEN_STATES = ("queued", "running")


class HarnessOperation(Base):
    __tablename__ = "harness_operations"

    operation_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    node_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("roy_nodes.node_id", ondelete="RESTRICT"))
    command_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text, server_default=text("'queued'"))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    coalesce_key: Mapped[str | None] = mapped_column(Text)
    preview_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("harness_operations.operation_id"))
    workspace_revision: Mapped[str | None] = mapped_column(Text)
    source_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    input_digest: Mapped[str | None] = mapped_column(Text)
    cwd_ref: Mapped[str | None] = mapped_column(Text)
    argv: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    deadline_s: Mapped[int | None] = mapped_column(Integer)
    observation: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    stdout_ref: Mapped[str | None] = mapped_column(Text)
    stderr_ref: Mapped[str | None] = mapped_column(Text)
    artifacts: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    exit_status: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    retry_evidence: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    claim_token: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class HarnessRevisionRetirement(Base):
    """Ревизия снята с использования навсегда: новые задачи на неё не ссылаются (`lock_active_revision`)."""

    __tablename__ = "harness_revision_retirements"

    revision_ref: Mapped[str] = mapped_column(
        ForeignKey("harness_workspace_revisions.revision_ref", ondelete="RESTRICT"), primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    node_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    operation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("harness_operations.operation_id", ondelete="RESTRICT"))
    retired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
