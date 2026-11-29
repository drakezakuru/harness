"""0075: цена владельца модели поверх базовой таблицы OpenRouter (a14-budget).

Тело — оригинал агента `migrations/0070_roy_model_prices.sql` (перенумерован в 0075).
"""

from alembic import op

revision = "0075"
down_revision = "0074"
branch_labels = None
depends_on = None

UPGRADE_SQL = r"""
-- Положить как backend/alembic/versions/0070_roy_model_prices.py (или применить SQL вручную).

CREATE TABLE IF NOT EXISTS roy_model_prices (
    model text PRIMARY KEY,
    input_usd_per_mtok numeric(24,12) NOT NULL CHECK (input_usd_per_mtok >= 0),
    output_usd_per_mtok numeric(24,12) NOT NULL CHECK (output_usd_per_mtok >= 0),
    updated_by uuid,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

GRANT SELECT, INSERT, UPDATE ON roy_model_prices TO swarmdeck_runtime;
"""

DOWNGRADE_SQL = "DROP TABLE IF EXISTS roy_model_prices;"


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    op.execute(DOWNGRADE_SQL)
