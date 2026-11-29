"""C13: состояние broker-сессий, страниц и сериализованных операций."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base


class BrowserSessionRow(Base):
    __tablename__ = "browser_sessions"
    __table_args__ = (
        CheckConstraint("state IN ('allocating','active_agent','handoff_pending','active_owner','resume_pending','suspended','lost','closing','closed')", name="ck_browser_sessions_state"),
        CheckConstraint("mode IN ('observe','interact')", name="ck_browser_sessions_mode"),
        CheckConstraint("revision >= 1", name="ck_browser_sessions_revision"),
        CheckConstraint("lease_epoch >= 0", name="ck_browser_sessions_epoch"),
        CheckConstraint("open_arguments_hash ~ '^sha256:[0-9a-f]{64}$'", name="ck_browser_sessions_open_hash"),
        Index("uq_browser_sessions_run_open_command", "run_id", "open_command_id", unique=True),
        Index(
            "uq_browser_sessions_live_run",
            "run_id",
            unique=True,
            postgresql_where=text("state NOT IN ('lost','closing','closed')"),
        ),
        Index("ix_browser_sessions_task", "task_id", "created_at"),
    )

    session_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    task_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("tasks.id"))
    run_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("agent_runs.run_id"))
    open_command_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    open_arguments_hash: Mapped[str] = mapped_column(Text)
    lease_epoch: Mapped[int] = mapped_column(BigInteger)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    state: Mapped[str] = mapped_column(Text)
    mode: Mapped[str] = mapped_column(Text)
    purpose: Mapped[str] = mapped_column(Text)
    resource_lease_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("resource_leases.resource_lease_id"))
    policy_version: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    renderer_handle: Mapped[str | None] = mapped_column(Text)
    handoff_ref: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    owner_note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BrowserPageRow(Base):
    __tablename__ = "browser_pages"
    __table_args__ = (Index("ix_browser_pages_session", "session_id", "opened_at"),)

    page_ref: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    session_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("browser_sessions.session_id", ondelete="CASCADE"))
    final_url: Mapped[str | None] = mapped_column(Text)
    renderer_page_handle: Mapped[str | None] = mapped_column(Text)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BrowserOperationRow(Base):
    __tablename__ = "browser_operations"
    __table_args__ = (
        UniqueConstraint("session_id", "command_id", name="uq_browser_operations_session_command"),
        CheckConstraint("kind IN ('navigate','click','type','extract','screenshot','download','close')", name="ck_browser_operations_kind"),
        CheckConstraint("state IN ('prepared','dispatched','succeeded','failed','unknown')", name="ck_browser_operations_state"),
        CheckConstraint("session_revision_after IS NULL OR session_revision_after >= 1", name="ck_browser_operations_revision"),
        CheckConstraint("arguments_hash ~ '^sha256:[0-9a-f]{64}$'", name="ck_browser_operations_hash"),
        Index("ix_browser_operations_session_created", "session_id", "created_at"),
    )

    operation_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    session_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("browser_sessions.session_id", ondelete="CASCADE"))
    command_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(Text)
    arguments_hash: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text, server_default=text("'prepared'"))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    session_revision_after: Mapped[int | None] = mapped_column(BigInteger)
    external_operation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("external_operations.operation_id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

