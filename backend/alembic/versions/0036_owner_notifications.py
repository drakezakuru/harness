"""Persistent owner notification preferences."""

from alembic import op
from swarmdeck.db import ddl

revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE owner_settings (
    singleton_id smallint PRIMARY KEY DEFAULT 1,
    quiet_start_utc_minute smallint,
    quiet_end_utc_minute smallint,
    owner_utc_offset_minutes smallint NOT NULL DEFAULT 180,
    digest_enabled boolean NOT NULL DEFAULT false,
    revision bigint NOT NULL DEFAULT 1,
    updated_by uuid,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_owner_settings_singleton CHECK (singleton_id = 1),
    CONSTRAINT ck_owner_settings_revision CHECK (revision >= 1),
    CONSTRAINT ck_owner_settings_utc_offset CHECK (owner_utc_offset_minutes BETWEEN -720 AND 840),
    CONSTRAINT ck_owner_settings_quiet_start CHECK (quiet_start_utc_minute IS NULL OR quiet_start_utc_minute BETWEEN 0 AND 1439),
    CONSTRAINT ck_owner_settings_quiet_end CHECK (quiet_end_utc_minute IS NULL OR quiet_end_utc_minute BETWEEN 0 AND 1439),
    CONSTRAINT ck_owner_settings_quiet_pair CHECK ((quiet_start_utc_minute IS NULL) = (quiet_end_utc_minute IS NULL))
)""")
    op.execute("INSERT INTO owner_settings (singleton_id) VALUES (1)")
    ddl.monotonic(op, "owner_settings", "revision")
    ddl.grant_runtime(op, "owner_settings", "SELECT", "UPDATE")


def downgrade() -> None:
    op.execute("DROP TABLE owner_settings")
