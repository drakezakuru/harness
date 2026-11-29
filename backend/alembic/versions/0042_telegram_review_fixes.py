"""Исправления ревью: происхождение запуска и устойчивый дедуп чата."""

from alembic import op

revision = "0042"
down_revision = "0041"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0040/0041 создают таблицы из текущих ORM-моделей, поэтому на чистой базе колонки уже есть;
    # IF NOT EXISTS нужен для баз, поднятых до этого исправления.
    op.execute("ALTER TABLE telegram_media_jobs ADD COLUMN IF NOT EXISTS origin_run_id uuid")
    op.execute("ALTER TABLE telegram_media_jobs ADD COLUMN IF NOT EXISTS origin_run_epoch bigint")
    op.execute(
        "ALTER TABLE telegram_chat_context ADD COLUMN IF NOT EXISTS seen_ids jsonb NOT NULL DEFAULT '[]'::jsonb"
    )


def downgrade() -> None:
    raise RuntimeError("0042 — часть исправлений ревью; откат только через owner-reviewed restore")
