"""0101_budget_price_estimated: add price_estimated column to budget_reservations.

Revision ID: 0101
Revises: 0100
"""

from __future__ import annotations

from alembic import op

revision = "0101"
down_revision = "0100"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE budget_reservations
          ADD COLUMN IF NOT EXISTS price_estimated boolean NOT NULL DEFAULT false;
        COMMENT ON COLUMN budget_reservations.price_estimated IS
          'Unknown tariff: upper_bound_usd is a known-component estimate, not a guaranteed ceiling';
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE budget_reservations DROP COLUMN IF EXISTS price_estimated;")
