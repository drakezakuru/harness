"""C17: метаданные артефактов, закрепления, защищённые файлы и история."""

from __future__ import annotations

import uuid
from datetime import datetime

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
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base

_NOW = func.now()


class ArtifactRow(Base):
    __tablename__ = "artifacts"
    __table_args__ = (
        UniqueConstraint(
            "owner_id", "classification", "content_digest", name="uq_artifacts_owner_class_digest"
        ),
        CheckConstraint("bytes >= 0", name="ck_artifacts_bytes"),
        CheckConstraint("content_digest ~ '^sha256:[0-9a-f]{64}$'", name="ck_artifacts_digest"),
        CheckConstraint(
            "classification IN ('owner_private','model_safe','secret')",
            name="ck_artifacts_classification",
        ),
        CheckConstraint(
            "state IN ('staged','available','quarantined','deleted')", name="ck_artifacts_state"
        ),
        CheckConstraint(
            "mime_type IN ('application/json','application/octet-stream','application/pdf',"
            "'image/jpeg','image/png','image/svg+xml','text/html','text/markdown','text/plain')",
            name="ck_artifacts_mime_type",
        ),
        Index("ix_artifacts_owner_created", "owner_id", "created_at"),
    )

    artifact_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid)
    task_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    content_digest: Mapped[str] = mapped_column(Text)
    bytes: Mapped[int] = mapped_column(BigInteger)
    mime_type: Mapped[str] = mapped_column(Text)
    classification: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text)
    derived_from: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("artifacts.artifact_id"))
    storage_key: Mapped[str] = mapped_column(Text, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class ArtifactTaskRow(Base):
    __tablename__ = "artifact_tasks"
    __table_args__ = (Index("ix_artifact_tasks_task", "task_id"),)

    artifact_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("artifacts.artifact_id", ondelete="RESTRICT"), primary_key=True
    )
    task_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class ArtifactPinRow(Base):
    __tablename__ = "artifact_pins"
    __table_args__ = (
        UniqueConstraint(
            "artifact_id", "kind", "ref_id", name="uq_artifact_pins_artifact_kind_ref"
        ),
        CheckConstraint(
            "kind IN ('favorite','outbox','operation','active_task','backup','journal','rollback_point')",
            name="ck_artifact_pins_kind",
        ),
        Index("ix_artifact_pins_ref", "kind", "ref_id"),
    )

    pin_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    artifact_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("artifacts.artifact_id", ondelete="RESTRICT")
    )
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(Text)
    ref_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class ProtectedFileRow(Base):
    __tablename__ = "protected_files"
    __table_args__ = (
        UniqueConstraint("owner_id", "root_id", "relative_name", name="uq_protected_files_owner_path"),
        CheckConstraint("revision >= 1", name="ck_protected_files_revision"),
        CheckConstraint("bytes >= 0", name="ck_protected_files_bytes"),
        CheckConstraint("content_digest ~ '^sha256:[0-9a-f]{64}$'", name="ck_protected_files_digest"),
        CheckConstraint(
            "classification IN ('owner_private','model_safe','secret')",
            name="ck_protected_files_classification",
        ),
        Index("ix_protected_files_owner_root", "owner_id", "root_id"),
    )

    file_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    root_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    relative_name: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    content_digest: Mapped[str] = mapped_column(Text)
    bytes: Mapped[int] = mapped_column(BigInteger)
    classification: Mapped[str] = mapped_column(Text)
    allowed_actions: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'"))
    current_artifact_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("artifacts.artifact_id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class FileVersionRow(Base):
    __tablename__ = "file_versions"
    __table_args__ = (
        CheckConstraint("revision >= 1", name="ck_file_versions_revision"),
        CheckConstraint("bytes >= 0", name="ck_file_versions_bytes"),
    )

    file_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("protected_files.file_id", ondelete="RESTRICT"), primary_key=True
    )
    revision: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    artifact_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("artifacts.artifact_id", ondelete="RESTRICT")
    )
    content_digest: Mapped[str] = mapped_column(Text)
    bytes: Mapped[int] = mapped_column(BigInteger)
    classification: Mapped[str] = mapped_column(Text)
    saved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class FileWriteIntentRow(Base):
    __tablename__ = "file_write_intents"
    __table_args__ = (
        UniqueConstraint("file_id", name="uq_file_write_intents_file_id"),
        CheckConstraint("expected_revision >= 1", name="ck_file_write_intents_expected_revision"),
        CheckConstraint("target_revision = expected_revision + 1", name="ck_file_write_intents_target_revision"),
        CheckConstraint("target_bytes >= 0", name="ck_file_write_intents_bytes"),
    )

    intent_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    file_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("protected_files.file_id", ondelete="RESTRICT")
    )
    expected_revision: Mapped[int] = mapped_column(BigInteger)
    expected_digest: Mapped[str] = mapped_column(Text)
    target_revision: Mapped[int] = mapped_column(BigInteger)
    content_artifact_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("artifacts.artifact_id", ondelete="RESTRICT")
    )
    target_digest: Mapped[str] = mapped_column(Text)
    target_bytes: Mapped[int] = mapped_column(BigInteger)
    staging_name: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


__all__ = [
    "ArtifactPinRow",
    "ArtifactRow",
    "FileVersionRow",
    "FileWriteIntentRow",
    "ProtectedFileRow",
]
