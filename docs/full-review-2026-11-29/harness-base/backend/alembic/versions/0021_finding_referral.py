"""FIND-01 (06): отметка «реферальная ссылка» у карточки находки. Ставится, если хотя бы один источник дал реферальную ссылку."""

from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE findings ADD COLUMN is_referral boolean NOT NULL DEFAULT false")
