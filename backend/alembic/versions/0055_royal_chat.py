"""idealswarm B1: сессии и сообщения чата с Главным, планы роя, шаблоны планов."""

import sqlalchemy as sa

from alembic import op
from swarmdeck.core.models import royal  # noqa: F401
from swarmdeck.core.models.base import Base
from swarmdeck.db import ddl

revision = "0055"
down_revision = "0054"
branch_labels = None
depends_on = None

_TABLES = ("chat_sessions", "chat_messages", "swarm_plans", "plan_templates")
_LATER_COLUMNS = {"chat_sessions": {"project_id", "mode"}}  # добавлены поздними ревизиями (0090, 0096), здесь таблицы строятся по текущей модели


def _frozen(name: str) -> sa.Table:
    source = Base.metadata.tables[name]
    skip = _LATER_COLUMNS.get(name, set())
    meta = sa.MetaData()
    return sa.Table(name, meta, *[c.copy() for c in source.columns if c.name not in skip], *[
        c.copy() for c in source.constraints if not isinstance(c, sa.PrimaryKeyConstraint) and not skip.intersection(col.name for col in c.columns)
    ]) if skip else source


def upgrade() -> None:
    bind = op.get_bind()
    for name in _TABLES:
        _frozen(name).create(bind)
    op.execute("ALTER TABLE chat_messages ADD CONSTRAINT ck_chat_messages_author CHECK (author IN ('owner','conductor','system'))")
    op.execute("ALTER TABLE swarm_plans ADD CONSTRAINT ck_swarm_plans_status CHECK (status IN ('proposed','dry_run','launched','rejected'))")
    op.execute("CREATE INDEX ix_chat_messages_session ON chat_messages(session_id, created_at)")
    ddl.grant_runtime(op, "chat_sessions", "SELECT", "INSERT", "UPDATE")
    ddl.grant_runtime(op, "chat_messages", "SELECT", "INSERT")
    ddl.grant_runtime(op, "swarm_plans", "SELECT", "INSERT", "UPDATE")
    ddl.grant_runtime(op, "plan_templates", "SELECT", "INSERT", "UPDATE")


def downgrade() -> None:
    for name in reversed(_TABLES):
        op.execute(f"DROP TABLE {name}")
