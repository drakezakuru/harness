"""Почтальон (единая точка исходящего TG): очередь `postman_messages`.

Дедуп по (source, dedupe_key), приоритеты alert/digest/info, инцидентные сообщения
не глушатся тихими часами (ПД-2). Отправку выполняет бот из очереди.
"""

from alembic import op

revision = "0064"
down_revision = "0063"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE IF NOT EXISTS postman_messages (
    message_id uuid PRIMARY KEY,
    source text NOT NULL,
    priority text NOT NULL CHECK (priority IN ('alert', 'digest', 'info')),
    incident boolean NOT NULL,
    text text NOT NULL,
    buttons jsonb NOT NULL DEFAULT '[]'::jsonb,
    dedupe_key text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    not_before timestamptz NOT NULL DEFAULT clock_timestamp(),
    sent_at timestamptz,
    sent_ref text,
    attempts integer NOT NULL DEFAULT 0,
    last_error text
)
""")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_postman_due ON postman_messages (not_before, created_at) "
        "WHERE sent_at IS NULL"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_postman_dedupe ON postman_messages "
        "(source, dedupe_key, created_at DESC)"
    )
    op.execute("GRANT SELECT, INSERT, UPDATE ON postman_messages TO swarmdeck_runtime")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS postman_messages")
