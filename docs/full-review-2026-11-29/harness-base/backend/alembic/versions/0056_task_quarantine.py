"""idealswarm: карантин задач после трёх неудач подряд; Главный готовит перепланирование."""

from alembic import op
from swarmdeck.core.models import royal  # noqa: F401
from swarmdeck.core.models.base import Base
from swarmdeck.db import ddl

revision = "0056"
down_revision = "0055"
branch_labels = None
depends_on = None


def upgrade() -> None:
    Base.metadata.tables["task_quarantine"].create(op.get_bind())
    op.execute("ALTER TABLE task_quarantine ADD CONSTRAINT ck_task_quarantine_status CHECK (status IN ('open','replanned','dismissed'))")
    ddl.grant_runtime(op, "task_quarantine", "SELECT", "INSERT", "UPDATE")


def downgrade() -> None:
    op.execute("DROP TABLE task_quarantine")
