"""C20/C21: SQLAlchemy-модели журнала и локальных точек возврата."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base

_NOW = text("now()")


class SessionRun(Base):
    __tablename__ = "session_runs"
    __table_args__ = (
        CheckConstraint("run_epoch >= 1 AND entry_count >= 0 AND last_seq >= 0", name="counters"),
        CheckConstraint(
            "(entry_count = 0 AND first_seq IS NULL AND last_seq = 0) OR "
            "(entry_count > 0 AND first_seq >= 1 AND last_seq = entry_count)",
            name="entry_bounds",
        ),
        CheckConstraint("(finished_at IS NULL) = (outcome IS NULL)", name="finished_outcome"),
        CheckConstraint("outcome IN ('completed', 'partial', 'failed', 'cancelled')", name="outcome"),
        CheckConstraint("retention_class IN ('standard', 'pinned')", name="retention_class"),
        CheckConstraint("parent_session_id IS NULL OR parent_session_id <> session_id", name="parent"),
        Index("ix_session_runs_task", "root_task_id", "task_id"),
        Index("ix_session_runs_parent", "parent_session_id"),
        Index("ix_session_runs_active", "started_at", postgresql_where=text("finished_at IS NULL")),
    )

    session_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id", ondelete="RESTRICT"))
    root_task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id", ondelete="RESTRICT"))
    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("agent_runs.run_id", ondelete="RESTRICT"), unique=True
    )
    run_epoch: Mapped[int] = mapped_column(BigInteger)
    parent_session_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("session_runs.session_id", ondelete="RESTRICT")
    )
    role: Mapped[str] = mapped_column(Text)
    subrole: Mapped[str | None] = mapped_column(Text)
    adapter: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    prompt_bundle_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    prompt_bundle_revision: Mapped[int | None] = mapped_column(BigInteger)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[str | None] = mapped_column(Text)
    entry_count: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    first_seq: Mapped[int | None] = mapped_column(BigInteger)
    last_seq: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    entries_truncated: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    transcript_artifact_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    last_rollback_point_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    retention_class: Mapped[str] = mapped_column(Text, server_default=text("'pinned'"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class JournalEntry(Base):
    __tablename__ = "journal_entries"
    __table_args__ = (
        UniqueConstraint("session_id", "seq", name="session_seq"),
        CheckConstraint("seq >= 1", name="seq"),
        CheckConstraint("kind ~ '^[a-z][a-z0-9_]{0,63}$'", name="kind"),
        CheckConstraint("redaction_state IN ('none', 'partial', 'full')", name="redaction_state"),
        CheckConstraint(
            "(payload_artifact_id IS NULL AND payload_digest IS NULL AND payload_bytes IS NULL "
            "AND payload_truncated = false) OR "
            "(payload_artifact_id IS NOT NULL AND payload_digest IS NOT NULL "
            "AND payload_bytes IS NOT NULL AND payload_bytes >= 0)",
            name="payload_metadata",
        ),
        Index("ix_journal_entries_occurred", "session_id", "occurred_at", "seq"),
    )

    entry_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("session_runs.session_id", ondelete="RESTRICT")
    )
    seq: Mapped[int] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(Text)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    actor_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("agent_runs.run_id", ondelete="RESTRICT")
    )
    operation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("external_operations.operation_id", ondelete="RESTRICT")
    )
    attempt_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("operation_attempts.attempt_id", ondelete="RESTRICT")
    )
    summary: Mapped[str] = mapped_column(Text)
    payload_artifact_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    payload_digest: Mapped[str | None] = mapped_column(Text)
    payload_bytes: Mapped[int | None] = mapped_column(BigInteger)
    payload_truncated: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    classification: Mapped[str] = mapped_column(Text, server_default=text("'model_safe'"))
    redaction_state: Mapped[str] = mapped_column(Text, server_default=text("'none'"))
    correlation_id: Mapped[uuid.UUID] = mapped_column(Uuid)


class RollbackPoint(Base):
    __tablename__ = "rollback_points"
    __table_args__ = (
        CheckConstraint("revision >= 1 AND consistency_epoch >= 0 AND target_revision >= 0", name="counters"),
        CheckConstraint("bytes >= 0 AND inodes >= 0", name="capacity"),
        CheckConstraint("scope IN ('task', 'run', 'release', 'system')", name="scope"),
        CheckConstraint("state IN ('capturing', 'ready', 'invalid')", name="state"),
        CheckConstraint("scope NOT IN ('task', 'run') OR task_id IS NOT NULL", name="task_scope"),
        CheckConstraint("scope <> 'run' OR run_id IS NOT NULL", name="run_scope"),
        CheckConstraint("scope <> 'release' OR release_id IS NOT NULL", name="release_scope"),
        Index("ix_rollback_points_task", "task_id", "captured_at"),
        Index("ix_rollback_points_run", "run_id", "captured_at"),
    )

    rollback_point_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    scope: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)
    trigger: Mapped[str] = mapped_column(Text)
    trigger_operation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("external_operations.operation_id", ondelete="RESTRICT")
    )
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tasks.id", ondelete="RESTRICT")
    )
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("agent_runs.run_id", ondelete="RESTRICT")
    )
    release_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    consistency_epoch: Mapped[int] = mapped_column(BigInteger)
    target_revision: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(Text)
    domains: Mapped[list[str]] = mapped_column(ARRAY(Text))
    manifest: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    manifest_artifact_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    db_watermark: Mapped[int | None] = mapped_column(BigInteger)
    file_snapshot_ref: Mapped[str | None] = mapped_column(Text)
    bytes: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    inodes: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    consumed_by_revert_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class RevertReceipt(Base):
    __tablename__ = "revert_receipts"
    __table_args__ = (
        CheckConstraint(
            "state IN ('prepared', 'applying', 'reverted', 'partial', 'failed', 'unknown')",
            name="state",
        ),
        CheckConstraint("mode IN ('safe', 'full')", name="mode"),
        CheckConstraint("expected_revision >= 0", name="expected_revision"),
        Index("ix_revert_receipts_point", "rollback_point_id", "created_at"),
    )

    revert_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    rollback_point_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("rollback_points.rollback_point_id", ondelete="RESTRICT")
    )
    expected_revision: Mapped[int] = mapped_column(BigInteger)
    mode: Mapped[str] = mapped_column(Text, server_default=text("'safe'"))
    state: Mapped[str] = mapped_column(Text)
    reverted_domains: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'"))
    skipped_domains: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    unreverted_effect_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid), server_default=text("'{}'"))
    new_epoch: Mapped[int | None] = mapped_column(BigInteger)
    resumed_state: Mapped[str] = mapped_column(Text, server_default=text("'paused'"))
    operation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
