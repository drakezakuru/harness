"""C11: закреплённая конфигурация источника (ревизии, модель, верхняя оценка цены) на момент создания запроса сверки."""

from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE verification_requests ADD COLUMN pins jsonb NOT NULL DEFAULT '[]'::jsonb")
