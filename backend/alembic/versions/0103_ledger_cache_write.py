"""0103_ledger_cache_write: add cache_write column to roy_usage_ledger.

Revision ID: 0103
Revises: 0102
"""

from __future__ import annotations

from alembic import op

revision = "0103"
down_revision = "0102"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE roy_usage_ledger "
        "ADD COLUMN IF NOT EXISTS cache_write bigint NOT NULL DEFAULT 0;"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE roy_usage_ledger DROP COLUMN IF EXISTS cache_write;")
