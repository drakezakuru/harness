"""0102_owner_path_allowances: single-use scoped owner path allowlist table (15 min TTL).

Revision ID: 0102
Revises: 0101
"""

from __future__ import annotations

from alembic import op

revision = "0102"
down_revision = "0101"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS owner_path_allowances (
          id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          session_id   uuid NOT NULL,
          action_kind  text NOT NULL,
          path_hash    text NOT NULL,
          expires_at   timestamptz NOT NULL,
          decided_by   uuid NOT NULL,
          consumed_at  timestamptz,
          created_at   timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX IF NOT EXISTS ix_owner_path_allowances_lookup
          ON owner_path_allowances (session_id, path_hash, expires_at);
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'swarmdeck_runtime') THEN
            GRANT SELECT, INSERT, UPDATE ON owner_path_allowances TO swarmdeck_runtime;
          END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS owner_path_allowances CASCADE;")
