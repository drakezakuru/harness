"""0104_harness_result_usage_profile: add usage and model_profile columns to harness_results.

Revision ID: 0104
Revises: 0103
"""

from __future__ import annotations

from alembic import op

revision = "0104"
down_revision = "0103"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE harness_results "
        "ADD COLUMN IF NOT EXISTS tokens_in bigint NOT NULL DEFAULT 0, "
        "ADD COLUMN IF NOT EXISTS tokens_out bigint NOT NULL DEFAULT 0, "
        "ADD COLUMN IF NOT EXISTS unknown_usage boolean NOT NULL DEFAULT false, "
        "ADD COLUMN IF NOT EXISTS usd double precision, "
        "ADD COLUMN IF NOT EXISTS elapsed_s double precision NOT NULL DEFAULT 0.0, "
        "ADD COLUMN IF NOT EXISTS model_profile text;"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE harness_results "
        "DROP COLUMN IF EXISTS model_profile, "
        "DROP COLUMN IF EXISTS elapsed_s, "
        "DROP COLUMN IF EXISTS usd, "
        "DROP COLUMN IF EXISTS unknown_usage, "
        "DROP COLUMN IF EXISTS tokens_out, "
        "DROP COLUMN IF EXISTS tokens_in;"
    )
