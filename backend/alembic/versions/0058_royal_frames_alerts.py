"""idealswarm: кадры браузерных задач (7 дней), уведомления роя, черновики ролей."""

import sqlalchemy as sa

from alembic import op
from swarmdeck.core.models import royal  # noqa: F401
from swarmdeck.core.models.base import Base
from swarmdeck.db import ddl

revision = "0058"
down_revision = "0057"
branch_labels = None
depends_on = None

_TABLES = ("task_frames", "swarm_alerts", "role_drafts")
# Колонки обязательства доставки добавлены поздней ревизией (0097); здесь таблица строится без них.
_LATER_COLUMNS = {"swarm_alerts": {
    "delivery_state", "attempt_no", "attempt_started_at", "next_attempt_at",
    "expires_at", "maybe_duplicate", "last_error",
}}


def _frozen(name: str) -> sa.Table:
    source = Base.metadata.tables[name]
    skip = _LATER_COLUMNS.get(name, set())
    if not skip:
        return source
    table = source.to_metadata(sa.MetaData())
    for column in skip:
        table._columns.remove(table.columns[column])  # копия таблицы без поздних колонок; исходная модель не меняется
    return table


def upgrade() -> None:
    bind = op.get_bind()
    for name in _TABLES:
        _frozen(name).create(bind)
    op.execute("CREATE INDEX ix_task_frames_task ON task_frames(task_id, created_at)")
    op.execute("CREATE INDEX ix_task_frames_created ON task_frames(created_at)")
    ddl.grant_runtime(op, "task_frames", "SELECT", "INSERT")
    ddl.grant_retention(op, "task_frames", "SELECT", "DELETE")
    ddl.grant_runtime(op, "swarm_alerts", "SELECT", "INSERT", "UPDATE")
    ddl.grant_runtime(op, "role_drafts", "SELECT", "INSERT")


def downgrade() -> None:
    for name in reversed(_TABLES):
        op.execute(f"DROP TABLE {name}")
