"""GW-02: счётчик подряд идущих сбоев источника — breaker открывается по порогу, а не от первого 5xx/таймаута."""

from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE sources ADD COLUMN consecutive_failures integer NOT NULL DEFAULT 0, "
        "ADD CONSTRAINT ck_sources_consecutive_failures CHECK (consecutive_failures >= 0)"
    )
