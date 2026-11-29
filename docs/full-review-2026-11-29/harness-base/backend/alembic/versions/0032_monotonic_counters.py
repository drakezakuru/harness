"""Счётчики, которые runtime мог бы уменьшить: ревизия и эпоха браузерной сессии, последовательность журнала, ревизия учёта попытки."""

from alembic import op
from swarmdeck.db import ddl

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None


def upgrade() -> None:
    ddl.monotonic(op, "browser_sessions", "revision", "lease_epoch")
    ddl.monotonic(op, "session_runs", "last_seq", "entry_count")
    ddl.monotonic(op, "operation_attempts", "accounting_revision")
