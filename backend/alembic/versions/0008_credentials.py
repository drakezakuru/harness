"""C18/DB-06 credentials, sources и append-only проверки."""

from alembic import op
from swarmdeck.db import ddl

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

_STATEMENTS = [
    """
CREATE TABLE credentials (
    credential_id uuid PRIMARY KEY,
    provider text NOT NULL,
    zone text NOT NULL,
    kind text NOT NULL,
    label text NOT NULL,
    mask text NOT NULL DEFAULT '',
    secret_ciphertext bytea,
    secret_nonce bytea,
    crypto_version text,
    key_version integer,
    secret_hmac bytea,
    secret_version bigint NOT NULL DEFAULT 1,
    manual_enabled boolean NOT NULL DEFAULT false,
    health text NOT NULL DEFAULT 'unverified',
    expires_at timestamptz,
    provenance text,
    harvested_at timestamptz,
    revision bigint NOT NULL DEFAULT 1,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_credentials_zone CHECK (zone IN ('owner', 'harvested')),
    CONSTRAINT ck_credentials_kind CHECK (kind IN
        ('api_key', 'bridge', 'proxy', 'search', 'session')),
    CONSTRAINT ck_credentials_health CHECK (health IN
        ('unverified', 'healthy', 'dead', 'exhausted', 'transient')),
    CONSTRAINT ck_credentials_versions CHECK (secret_version >= 1 AND revision >= 1),
    CONSTRAINT ck_credentials_mask CHECK (char_length(mask) <= 4),
    CONSTRAINT ck_credentials_cipher_fields CHECK (
        (secret_ciphertext IS NULL AND secret_nonce IS NULL AND crypto_version IS NULL
            AND key_version IS NULL AND secret_hmac IS NULL)
        OR
        (secret_ciphertext IS NOT NULL AND secret_nonce IS NOT NULL AND crypto_version IS NOT NULL
            AND key_version IS NOT NULL AND secret_hmac IS NOT NULL)
    ),
    CONSTRAINT ck_credentials_nonce CHECK
        (secret_nonce IS NULL OR octet_length(secret_nonce) = 12),
    CONSTRAINT ck_credentials_hmac CHECK
        (secret_hmac IS NULL OR octet_length(secret_hmac) = 32),
    CONSTRAINT ck_credentials_provider CHECK (provider ~ '^[a-z0-9][a-z0-9._-]{0,63}$')
)""",
    """
CREATE UNIQUE INDEX uq_credentials_zone_secret_hmac
    ON credentials (zone, secret_hmac) WHERE secret_hmac IS NOT NULL""",
    "CREATE INDEX ix_credentials_zone_provider ON credentials (zone, provider)",
    """
CREATE TABLE credential_ingestion_receipts (
    command_id uuid PRIMARY KEY,
    credential_id uuid NOT NULL REFERENCES credentials (credential_id),
    request_hmac bytea NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_credential_ingestion_receipts_request_hmac
        CHECK (octet_length(request_hmac) = 32)
)""",
    "CREATE INDEX ix_credential_ingestion_receipts_credential ON credential_ingestion_receipts (credential_id)",
    """
CREATE TABLE sources (
    source_id uuid PRIMARY KEY,
    credential_id uuid NOT NULL REFERENCES credentials (credential_id),
    kind text NOT NULL,
    base_url text NOT NULL,
    endpoint_policy_id uuid NOT NULL,
    protocol text NOT NULL,
    model_aliases text[] NOT NULL DEFAULT '{}',
    capabilities text[] NOT NULL DEFAULT '{}',
    manual_enabled boolean NOT NULL DEFAULT false,
    health text NOT NULL DEFAULT 'unverified',
    breaker text NOT NULL DEFAULT 'closed',
    retry_at timestamptz,
    input_price_usd_per_million numeric(24,12),
    output_price_usd_per_million numeric(24,12),
    price_revision bigint NOT NULL DEFAULT 1,
    revision bigint NOT NULL DEFAULT 1,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_sources_kind CHECK (kind IN ('provider', 'bridge')),
    CONSTRAINT ck_sources_protocol CHECK (protocol IN ('openai_chat', 'anthropic_messages')),
    CONSTRAINT ck_sources_health CHECK (health IN
        ('unverified', 'healthy', 'dead', 'exhausted', 'transient')),
    CONSTRAINT ck_sources_breaker CHECK (breaker IN ('closed', 'open', 'half_open')),
    CONSTRAINT ck_sources_revisions CHECK (revision >= 1 AND price_revision >= 1),
    CONSTRAINT ck_sources_input_price CHECK
        (input_price_usd_per_million IS NULL OR input_price_usd_per_million >= 0),
    CONSTRAINT ck_sources_output_price CHECK
        (output_price_usd_per_million IS NULL OR output_price_usd_per_million >= 0),
    CONSTRAINT ck_sources_base_url CHECK (length(base_url) BETWEEN 1 AND 2048)
)""",
    "CREATE INDEX ix_sources_credential_revision ON sources (credential_id, revision)",
    """
CREATE TABLE credential_audit (
    audit_id uuid PRIMARY KEY,
    credential_id uuid NOT NULL REFERENCES credentials (credential_id),
    source_id uuid REFERENCES sources (source_id),
    actor_id text NOT NULL,
    context_kind text NOT NULL,
    action text NOT NULL,
    purpose text,
    outcome text NOT NULL,
    credential_revision bigint NOT NULL,
    secret_version bigint NOT NULL,
    source_revision bigint,
    run_id uuid,
    operation_id uuid,
    details jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_credential_audit_outcome CHECK (outcome IN ('success', 'denied')),
    CONSTRAINT ck_credential_audit_revisions CHECK
        (credential_revision >= 1 AND secret_version >= 1
            AND (source_revision IS NULL OR source_revision >= 1)),
    CONSTRAINT ck_credential_audit_details CHECK (jsonb_typeof(details) = 'object')
)""",
    "CREATE INDEX ix_credential_audit_credential_time ON credential_audit (credential_id, created_at)",
    """
CREATE TABLE credential_checks (
    check_id uuid PRIMARY KEY,
    credential_id uuid NOT NULL REFERENCES credentials (credential_id),
    source_id uuid REFERENCES sources (source_id),
    actor_id text NOT NULL,
    method text NOT NULL,
    availability text NOT NULL,
    purpose text NOT NULL,
    operation_id uuid,
    usage_id uuid,
    checked_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_credential_checks_method CHECK
        (method IN ('liveness', 'selected_verification')),
    CONSTRAINT ck_credential_checks_availability CHECK
        (availability IN ('healthy', 'dead', 'transient', 'unsupported'))
)""",
    "CREATE INDEX ix_credential_checks_credential_time ON credential_checks (credential_id, checked_at)",
]


def upgrade() -> None:
    for statement in _STATEMENTS:
        op.execute(statement)
    ddl.monotonic(op, "credentials", "revision", "secret_version")
    ddl.monotonic(op, "sources", "revision", "price_revision")
    ddl.append_only(op, "credential_audit")
    ddl.append_only(op, "credential_ingestion_receipts")
    ddl.append_only(op, "credential_checks")
    ddl.grant_runtime(op, "credentials", "SELECT", "INSERT", "UPDATE")
    ddl.grant_runtime(op, "sources", "SELECT", "INSERT", "UPDATE")
    ddl.grant_runtime(op, "credential_audit", "SELECT", "INSERT")
    ddl.grant_runtime(op, "credential_ingestion_receipts", "SELECT", "INSERT")
    ddl.grant_runtime(op, "credential_checks", "SELECT", "INSERT")
