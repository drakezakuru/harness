"""FIND-07: таблица учёта попыток claim (состояния и маршрут; без секретов, DELETE не выдаётся)."""

from alembic import op
from swarmdeck.core.models import claims  # noqa: F401
from swarmdeck.core.models.base import Base
from swarmdeck.db import ddl

revision = "0049"
down_revision = "0048"
branch_labels = None
depends_on = None


def upgrade() -> None:
    Base.metadata.tables["claim_attempts"].create(op.get_bind())
    ddl.grant_runtime(op, "claim_attempts", "SELECT", "INSERT", "UPDATE")


def downgrade() -> None:
    op.execute("DROP TABLE claim_attempts")
