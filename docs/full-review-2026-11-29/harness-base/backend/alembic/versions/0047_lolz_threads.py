"""C16: темы форума lolz из согласованных разделов халявы. Тела — после редактора секретов."""

from alembic import op
from swarmdeck.core.models import lolz  # noqa: F401
from swarmdeck.core.models.base import Base
from swarmdeck.db import ddl

revision = "0047"
down_revision = "0046"
branch_labels = None
depends_on = None


def upgrade() -> None:
    Base.metadata.tables["lolz_threads"].create(op.get_bind())
    ddl.grant_runtime(op, "lolz_threads", "SELECT", "INSERT", "UPDATE")
    op.execute("CREATE INDEX ix_lolz_threads_forum ON lolz_threads(forum_id, thread_id)")


def downgrade() -> None:
    op.execute("DROP TABLE lolz_threads")
