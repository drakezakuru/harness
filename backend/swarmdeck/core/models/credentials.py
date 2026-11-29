"""DB-06: credentials, sources и append-only аудит."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    Text,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from swarmdeck.core.models.base import Base

_HEALTH_CHECK = "health IN ('unverified', 'healthy', 'dead', 'exhausted', 'transient')"


class CredentialRow(Base):
    __tablename__ = "credentials"
    __table_args__ = (
        CheckConstraint("zone IN ('owner', 'harvested')", name="zone"),
        CheckConstraint("kind IN ('api_key', 'bridge', 'proxy', 'search', 'session')", name="kind"),
        CheckConstraint(_HEALTH_CHECK, name="health"),
        CheckConstraint("revision >= 1 AND secret_version >= 1", name="revision_version"),
        CheckConstraint("char_length(mask) <= 4", name="mask_length"),
        CheckConstraint(
            "(secret_ciphertext IS NULL AND secret_nonce IS NULL AND crypto_version IS NULL "
            "AND key_version IS NULL AND secret_hmac IS NULL) OR "
            "(secret_ciphertext IS NOT NULL AND secret_nonce IS NOT NULL "
            "AND crypto_version IS NOT NULL AND key_version IS NOT NULL "
            "AND secret_hmac IS NOT NULL)",
            name="encrypted_fields",
        ),
        CheckConstraint("secret_nonce IS NULL OR octet_length(secret_nonce) = 12", name="nonce_length"),
        CheckConstraint("secret_hmac IS NULL OR octet_length(secret_hmac) = 32", name="hmac_length"),
        CheckConstraint("key_version IS NULL OR key_version >= 1", name="key_version"),
        CheckConstraint("hmac_version >= 1", name="hmac_version"),
        CheckConstraint("provider ~ '^[a-z0-9][a-z0-9._-]{0,63}$'", name="provider"),
        Index(
            "uq_credentials_zone_secret_hmac",
            "zone",
            "secret_hmac",
            unique=True,
            postgresql_where=text("secret_hmac IS NOT NULL"),
        ),
        Index("ix_credentials_zone_provider", "zone", "provider"),
    )

    credential_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    zone: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    label: Mapped[str] = mapped_column(Text, nullable=False)
    endpoint_policy_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)  # NULL — ключи до 0043
    mask: Mapped[str] = mapped_column(Text, nullable=False, default="")
    secret_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    secret_nonce: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    crypto_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    key_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    secret_hmac: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    hmac_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    secret_version: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1)
    manual_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    health: Mapped[str] = mapped_column(Text, nullable=False, default="unverified")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    provenance: Mapped[str | None] = mapped_column(Text, nullable=True)
    harvested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    def __repr__(self) -> str:
        return (
            f"CredentialRow(credential_id={self.credential_id!r}, provider={self.provider!r}, "
            f"zone={self.zone!r}, manual_enabled={self.manual_enabled!r}, health={self.health!r})"
        )


class CredentialIngestionReceiptRow(Base):
    __tablename__ = "credential_ingestion_receipts"
    __table_args__ = (
        CheckConstraint("octet_length(request_hmac) = 32", name="request_hmac_length"),
        CheckConstraint("hmac_version >= 1", name="hmac_version"),
        Index("ix_credential_ingestion_receipts_credential", "credential_id"),
    )

    command_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    credential_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("credentials.credential_id"), nullable=False
    )
    request_hmac: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    hmac_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    def __repr__(self) -> str:
        return f"CredentialIngestionReceiptRow(command_id={self.command_id!r})"


class SourceRow(Base):
    __tablename__ = "sources"
    __table_args__ = (
        CheckConstraint("kind IN ('provider', 'bridge')", name="kind"),
        CheckConstraint("protocol IN ('openai_chat', 'anthropic_messages')", name="protocol"),
        CheckConstraint(_HEALTH_CHECK, name="health"),
        CheckConstraint("breaker IN ('closed', 'open', 'half_open')", name="breaker"),
        CheckConstraint("revision >= 1 AND price_revision >= 1", name="revision"),
        CheckConstraint("consecutive_failures >= 0", name="consecutive_failures"),
        CheckConstraint(
            "input_price_usd_per_million IS NULL OR input_price_usd_per_million >= 0",
            name="input_price_nonnegative",
        ),
        CheckConstraint(
            "output_price_usd_per_million IS NULL OR output_price_usd_per_million >= 0",
            name="output_price_nonnegative",
        ),
        Index("ix_sources_credential_revision", "credential_id", "revision"),
    )

    source_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    credential_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("credentials.credential_id"), nullable=False
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    base_url: Mapped[str] = mapped_column(Text, nullable=False)
    endpoint_policy_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    protocol: Mapped[str] = mapped_column(Text, nullable=False)
    model_aliases: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, default=list)
    capabilities: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, default=list)
    manual_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    health: Mapped[str] = mapped_column(Text, nullable=False, default="unverified")
    breaker: Mapped[str] = mapped_column(Text, nullable=False, default="closed")
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    input_price_usd_per_million: Mapped[Decimal | None] = mapped_column(Numeric(24, 12), nullable=True)
    output_price_usd_per_million: Mapped[Decimal | None] = mapped_column(Numeric(24, 12), nullable=True)
    price_revision: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    def __repr__(self) -> str:
        return (
            f"SourceRow(source_id={self.source_id!r}, credential_id={self.credential_id!r}, "
            f"kind={self.kind!r}, manual_enabled={self.manual_enabled!r}, health={self.health!r})"
        )


class CredentialAuditRow(Base):
    __tablename__ = "credential_audit"

    audit_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    credential_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("credentials.credential_id"), nullable=False
    )
    source_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("sources.source_id"), nullable=True
    )
    actor_id: Mapped[str] = mapped_column(Text, nullable=False)
    context_kind: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    purpose: Mapped[str | None] = mapped_column(Text, nullable=True)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    credential_revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    secret_version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_revision: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    operation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    def __repr__(self) -> str:
        return f"CredentialAuditRow(audit_id={self.audit_id!r}, action={self.action!r})"


class CredentialCheckRow(Base):
    __tablename__ = "credential_checks"
    __table_args__ = (
        CheckConstraint("availability IN ('healthy', 'dead', 'transient', 'unsupported')",
                        name="availability"),
        CheckConstraint("method IN ('liveness', 'selected_verification')", name="method"),
    )

    check_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    credential_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("credentials.credential_id"), nullable=False
    )
    source_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("sources.source_id"), nullable=True
    )
    actor_id: Mapped[str] = mapped_column(Text, nullable=False)
    method: Mapped[str] = mapped_column(Text, nullable=False)
    availability: Mapped[str] = mapped_column(Text, nullable=False)
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    operation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    usage_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    def __repr__(self) -> str:
        return f"CredentialCheckRow(check_id={self.check_id!r}, availability={self.availability!r})"
