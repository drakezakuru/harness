"""Черновики постов канала (Telegram HTML): без права DELETE у рантайма."""

from alembic import op
from swarmdeck.core.models import posts  # noqa: F401
from swarmdeck.core.models.base import Base
from swarmdeck.db import ddl

revision = "0052"
down_revision = "0050"
branch_labels = None
depends_on = None


def upgrade() -> None:
    Base.metadata.tables["post_drafts"].create(op.get_bind())
    ddl.grant_runtime(op, "post_drafts", "SELECT", "INSERT", "UPDATE")


def downgrade() -> None:
    op.execute("DROP TABLE post_drafts")
