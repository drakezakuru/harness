"""Реестр рабочих снимков harness (A2): upload-операция и неизменяемая ревизия.

Эта стадия только хранит состояние; переходы (staging/verify/activate), публикация и cleanup
реализует stage03. Манифест — канонические байты `harness.workspace_manifest`: они не
доказывают, что файлы лежат на сервере.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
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

_NOW = func.now()

UPLOAD_STATES = ("registered", "staging", "verifying", "verified", "active", "failed", "expired")


class HarnessUploadOperation(Base):
    __tablename__ = "harness_upload_operations"

    upload_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    node_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("roy_nodes.node_id", ondelete="RESTRICT"))
    command_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    state: Mapped[str] = mapped_column(Text, server_default=text("'registered'"))
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    staging_id: Mapped[str] = mapped_column(Text)
    staging_locator: Mapped[str] = mapped_column(Text)
    manifest: Mapped[bytes] = mapped_column(LargeBinary)
    manifest_format: Mapped[str] = mapped_column(Text, server_default=text("'manifest-v1'"))
    manifest_sha256: Mapped[str] = mapped_column(Text)
    files_count: Mapped[int] = mapped_column(Integer)
    total_bytes: Mapped[int] = mapped_column(BigInteger)
    generation: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    frozen_generation: Mapped[int | None] = mapped_column(BigInteger)
    frozen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_generation: Mapped[int | None] = mapped_column(BigInteger)
    verified_manifest_sha256: Mapped[str | None] = mapped_column(Text)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published_marker: Mapped[str | None] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # FK на harness_workspace_revisions.revision_ref задан миграцией; в модели его нет, чтобы не
    # создавать цикл таблиц для metadata.
    workspace_revision_ref: Mapped[str | None] = mapped_column(Text)
    cleanup_refs: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    error_code: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class HarnessWorkspaceRevision(Base):
    """Опубликованный снимок: строка не меняется и не удаляется (триггер + права runtime)."""

    __tablename__ = "harness_workspace_revisions"

    revision_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    revision_ref: Mapped[str] = mapped_column(Text, unique=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    node_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("roy_nodes.node_id", ondelete="RESTRICT"))
    upload_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("harness_upload_operations.upload_id", ondelete="RESTRICT"), unique=True
    )
    verified_generation: Mapped[int] = mapped_column(BigInteger)
    staging_id: Mapped[str] = mapped_column(Text)
    manifest: Mapped[bytes] = mapped_column(LargeBinary)
    manifest_format: Mapped[str] = mapped_column(Text, server_default=text("'manifest-v1'"))
    manifest_sha256: Mapped[str] = mapped_column(Text)
    verified_manifest_sha256: Mapped[str] = mapped_column(Text)
    files_count: Mapped[int] = mapped_column(Integer)
    total_bytes: Mapped[int] = mapped_column(BigInteger)
    published_marker: Mapped[str] = mapped_column(Text)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
