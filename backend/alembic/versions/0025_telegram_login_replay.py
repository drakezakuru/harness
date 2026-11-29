"""Защита от повтора входа через Telegram: отпечатки принятых подписанных данных (хранятся двое суток, старые удаляет сам вход)."""

from alembic import op
from swarmdeck.db import ddl

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
CREATE TABLE telegram_logins (
    fingerprint text PRIMARY KEY,
    seen_at     timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_telegram_logins_fingerprint CHECK (fingerprint ~ '^[0-9a-f]{64}$')
)"""
    )
    op.execute("CREATE INDEX ix_telegram_logins_seen ON telegram_logins (seen_at)")
    ddl.grant_runtime(op, "telegram_logins", "SELECT", "INSERT", "DELETE")
