"""idealswarm B3: указания владельца работающему агенту (steer / смена цели)."""

from alembic import op
from swarmdeck.core.models import royal  # noqa: F401
from swarmdeck.core.models.base import Base
from swarmdeck.db import ddl

revision = "0057"
down_revision = "0056"
branch_labels = None
depends_on = None


def upgrade() -> None:
    Base.metadata.tables["task_overrides"].create(op.get_bind())
    op.execute("ALTER TABLE task_overrides ADD CONSTRAINT ck_task_overrides_kind CHECK (kind IN ('steer','goal'))")
    op.execute("CREATE INDEX ix_task_overrides_pending ON task_overrides(task_id, created_at) WHERE consumed_at IS NULL")
    ddl.grant_runtime(op, "task_overrides", "SELECT", "INSERT", "UPDATE")


def downgrade() -> None:
    op.execute("DROP TABLE task_overrides")
