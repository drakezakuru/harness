"""Opt-in Telegram schedules, durable update inbox and reconciliations."""
from alembic import op
from swarmdeck.core.models import telegram_runtime  # noqa: F401
from swarmdeck.core.models.base import Base
from swarmdeck.db import ddl

revision = "0041"
down_revision = "0040"
branch_labels = None
depends_on = None


def upgrade():
    for name in ("telegram_schedules", "telegram_schedule_runs", "telegram_inbox", "telegram_reconciliations"):
        Base.metadata.tables[name].create(op.get_bind())
        ddl.grant_runtime(op, name, "SELECT", "INSERT", *(() if name == "telegram_reconciliations" else ("UPDATE",)))
    ddl.append_only(op, "telegram_reconciliations")
    op.execute("CREATE UNIQUE INDEX ux_telegram_schedule_subject ON telegram_schedules(owner_id, kind, subject_id)")
    op.execute("ALTER TABLE telegram_schedules ADD CONSTRAINT ck_telegram_schedule_kind CHECK (kind IN ('watch','draft'))")
    op.execute("ALTER TABLE telegram_schedules ADD CONSTRAINT ck_telegram_schedule_interval CHECK (interval_seconds >= 60)")


def downgrade():
    raise RuntimeError("0041 retains owner reconciliation history")
