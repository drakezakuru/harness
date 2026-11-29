"""Режим доверия к claim и append-only аудит его изменений."""

from alembic import op
from swarmdeck.db import ddl

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE claim_trust_settings (
    singleton_id smallint PRIMARY KEY DEFAULT 1,
    mode text NOT NULL DEFAULT 'auto',
    revision bigint NOT NULL DEFAULT 1,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_claim_trust_settings_singleton CHECK (singleton_id = 1),
    CONSTRAINT ck_claim_trust_settings_mode CHECK (mode IN ('auto', 'confirm')),
    CONSTRAINT ck_claim_trust_settings_revision CHECK (revision >= 1)
)""")
    op.execute("INSERT INTO claim_trust_settings (singleton_id) VALUES (1)")
    op.execute("""
CREATE TABLE audit_log (
    audit_id uuid PRIMARY KEY,
    actor_id uuid NOT NULL,
    action text NOT NULL,
    entity_type text NOT NULL,
    entity_id uuid NOT NULL,
    before_state jsonb NOT NULL,
    after_state jsonb NOT NULL,
    revision bigint NOT NULL,
    occurred_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_audit_log_action CHECK (length(action) BETWEEN 1 AND 128),
    CONSTRAINT ck_audit_log_entity_type CHECK (length(entity_type) BETWEEN 1 AND 64),
    CONSTRAINT ck_audit_log_before_object CHECK (jsonb_typeof(before_state) = 'object'),
    CONSTRAINT ck_audit_log_after_object CHECK (jsonb_typeof(after_state) = 'object'),
    CONSTRAINT ck_audit_log_revision CHECK (revision >= 1),
    CONSTRAINT uq_audit_log_entity_revision UNIQUE (entity_type, entity_id, revision)
)""")
    op.execute("CREATE INDEX ix_audit_log_entity_time ON audit_log (entity_type, entity_id, occurred_at)")
    ddl.monotonic(op, "claim_trust_settings", "revision")
    ddl.append_only(op, "audit_log")
    ddl.grant_runtime(op, "claim_trust_settings", "SELECT", "UPDATE")
    ddl.grant_runtime(op, "audit_log", "SELECT", "INSERT")


def downgrade() -> None:
    op.execute("DROP TABLE audit_log")
    op.execute("DROP TABLE claim_trust_settings")
