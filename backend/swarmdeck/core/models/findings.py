"""Таблицы C10: находки, ревизии предложений, доказательства и решения владельца."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base

_NOW = func.now()


class OfferIdentityRow(Base):
    __tablename__ = "offer_identities"

    offer_identity_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    service_id: Mapped[str] = mapped_column(Text)
    offer_kind: Mapped[str] = mapped_column(Text)
    plan_ref: Mapped[str] = mapped_column(Text, server_default=text("''"))
    campaign_ref: Mapped[str] = mapped_column(Text, server_default=text("''"))
    normalization_version: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class OfferRevisionRow(Base):
    __tablename__ = "offer_revisions"

    offer_revision_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    offer_identity_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("offer_identities.offer_identity_id"))
    normalization_version: Mapped[int] = mapped_column(BigInteger)
    material_digest: Mapped[str] = mapped_column(Text)
    previous_offer_revision_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("offer_revisions.offer_revision_id")
    )
    change_summary: Mapped[str | None] = mapped_column(Text)
    terms: Mapped[dict[str, Any]] = mapped_column(JSONB)
    assessment: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class EvidenceRow(Base):
    __tablename__ = "evidence"

    evidence_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    operation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("external_operations.operation_id"))
    artifact_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("artifacts.artifact_id"))
    producer: Mapped[str] = mapped_column(Text)
    url: Mapped[str | None] = mapped_column(Text)
    source_kind: Mapped[str] = mapped_column(Text)
    observation_status: Mapped[str] = mapped_column(Text)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    content_digest: Mapped[str] = mapped_column(Text)
    classification: Mapped[str] = mapped_column(Text)
    quote: Mapped[str | None] = mapped_column(Text)
    quote_locator: Mapped[str | None] = mapped_column(Text)
    interpretation: Mapped[str | None] = mapped_column(Text)
    credentials_redacted: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))  # в странице был ключ: сервер вырезал его
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class FindingRow(Base):
    __tablename__ = "findings"

    finding_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    offer_identity_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("offer_identities.offer_identity_id"))
    offer_revision_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("offer_revisions.offer_revision_id"))
    status: Mapped[str] = mapped_column(Text, server_default=text("'new'"))
    favorite: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    is_referral: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    credentials_in_post: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))  # только флаг, значение ключа не хранится (→ п. B6)
    verification_status: Mapped[str] = mapped_column(Text, server_default=text("'unconfirmed'"))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    profile_refs: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(Uuid), server_default=text("'{}'"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)


class FindingEvidenceRow(Base):
    __tablename__ = "finding_evidence"

    finding_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("findings.finding_id", ondelete="CASCADE"), primary_key=True
    )
    evidence_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("evidence.evidence_id"), primary_key=True)


class OfferDecisionRow(Base):
    __tablename__ = "offer_decisions"

    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    offer_revision_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("offer_revisions.offer_revision_id"), primary_key=True
    )
    decision: Mapped[str] = mapped_column(Text)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_NOW)
    command_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
