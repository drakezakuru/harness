"""Предложенные патчи агентов: текст diff, digest и решение владельца (принятие ≠ выкладка, → п. B41)."""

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
    Integer,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base


class PatchRow(Base):
    __tablename__ = "patches"
    __table_args__ = (
        CheckConstraint("state IN ('proposed', 'accepted', 'rejected')", name="state"),
        CheckConstraint("digest ~ '^sha256:[0-9a-f]{64}$'", name="digest"),
        Index("ux_patches_digest_base", "digest", "base_label", unique=True),
    )

    patch_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    task_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True))
    run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True))
    base_label: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    diff_text: Mapped[str] = mapped_column(Text, nullable=False)
    digest: Mapped[str] = mapped_column(Text, nullable=False)
    files: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    additions: Mapped[int] = mapped_column(Integer, nullable=False)
    deletions: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'proposed'"))
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("1"))
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PatchCandidateRow(Base):
    """Кандидат релиза на основе принятого патча (OPS-04): закреплённый digest, база, файлы и результат проверки базы.
    Готовый кандидат неизменяем; выкладку он не создаёт и не запускает (→ п. B41)."""

    __tablename__ = "patch_candidates"
    __table_args__ = (
        CheckConstraint("state IN ('ready', 'blocked')", name="state"),
        CheckConstraint("candidate_digest ~ '^sha256:[0-9a-f]{64}$'", name="digest"),
        CheckConstraint("(state = 'blocked') = (block_reason IS NOT NULL)", name="reason"),
        Index("ux_patch_candidates_digest", "candidate_digest", unique=True),
    )

    candidate_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    patch_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("patches.patch_id"), nullable=False, unique=True)
    candidate_digest: Mapped[str] = mapped_column(Text, nullable=False)
    patch_digest: Mapped[str] = mapped_column(Text, nullable=False)
    base_label: Mapped[str] = mapped_column(Text, nullable=False)
    files: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    base_check: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    block_reason: Mapped[str | None] = mapped_column(Text)
    checks: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
