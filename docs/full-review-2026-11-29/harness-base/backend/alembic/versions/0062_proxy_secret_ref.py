"""Пул прокси: колонка `secret_ref` (имя файла в /etc/swarmdeck/secrets/proxies/, пароль не в адресе)."""

from alembic import op

revision = "0062"
down_revision = "0061"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE proxy_pool ADD COLUMN IF NOT EXISTS secret_ref TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE proxy_pool DROP COLUMN IF EXISTS secret_ref")
