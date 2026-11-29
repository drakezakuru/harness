"""Политика адреса, под которую выдан ключ: источник должен совпадать с ней."""

from alembic import op

revision = "0043"
down_revision = "0042"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # NULL у прежних ключей: для них проверка при создании источника не действует
    op.execute("ALTER TABLE credentials ADD COLUMN IF NOT EXISTS endpoint_policy_id uuid")


def downgrade() -> None:
    raise RuntimeError("0043 — добавляет колонку; откат только через owner-reviewed restore")
