"""idealswarm C13: кандидаты разведчика jailbreak-репозиториев (принимает только владелец), настройки модели Главного."""

from alembic import op
from swarmdeck.core.models import royal  # noqa: F401
from swarmdeck.core.models.base import Base
from swarmdeck.db import ddl

revision = "0059"
down_revision = "0058"
branch_labels = None
depends_on = None


def upgrade() -> None:
    Base.metadata.tables["scout_candidates"].create(op.get_bind())
    Base.metadata.tables["conductor_settings"].create(op.get_bind())
    op.execute("ALTER TABLE conductor_settings ADD CONSTRAINT ck_conductor_singleton CHECK (id = 1)")
    op.execute("INSERT INTO conductor_settings (id) VALUES (1)")
    ddl.grant_runtime(op, "conductor_settings", "SELECT", "UPDATE")
    op.execute("ALTER TABLE scout_candidates ADD CONSTRAINT ck_scout_status CHECK (status IN ('new','accepted','ignored'))")
    ddl.grant_runtime(op, "scout_candidates", "SELECT", "INSERT", "UPDATE")


def downgrade() -> None:
    op.execute("DROP TABLE conductor_settings")
    op.execute("DROP TABLE scout_candidates")
