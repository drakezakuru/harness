"""OPS-04: кандидат релиза на основе принятого патча (закреплённый digest, проверка базы). Деплой не создаётся."""

from alembic import op
from swarmdeck.core.models import patches  # noqa: F401
from swarmdeck.core.models.base import Base
from swarmdeck.db import ddl

revision = "0046"
down_revision = "0045"
branch_labels = None
depends_on = None


def upgrade() -> None:
    Base.metadata.tables["patch_candidates"].create(op.get_bind())
    ddl.grant_runtime(op, "patch_candidates", "SELECT", "INSERT", "UPDATE")


def downgrade() -> None:
    op.execute("DROP TABLE patch_candidates")
