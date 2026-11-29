"""ORCH-04: «Запустить сейчас» (метка порядка) и однократный алерт о голодании очереди."""

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE tasks ADD COLUMN run_now_at timestamptz")
    op.execute("ALTER TABLE tasks ADD COLUMN queue_alerted_at timestamptz")
    op.execute(
        "CREATE INDEX ix_tasks_run_now ON tasks (run_now_at) WHERE run_now_at IS NOT NULL AND state = 'queued'"
    )
