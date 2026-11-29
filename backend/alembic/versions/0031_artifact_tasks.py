"""C17: связь артефакта с задачами — одинаковое содержимое у разных задач не теряется из списка второй задачи."""

from alembic import op
from swarmdeck.db import ddl

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE artifact_tasks (
    artifact_id uuid NOT NULL REFERENCES artifacts(artifact_id) ON DELETE RESTRICT,
    task_id uuid NOT NULL,  -- как artifacts.task_id: без FK
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (artifact_id, task_id)
)""")
    op.execute("CREATE INDEX ix_artifact_tasks_task ON artifact_tasks (task_id)")
    op.execute("INSERT INTO artifact_tasks (artifact_id, task_id) SELECT artifact_id, task_id FROM artifacts WHERE task_id IS NOT NULL")
    ddl.grant_runtime(op, "artifact_tasks", "SELECT", "INSERT")
