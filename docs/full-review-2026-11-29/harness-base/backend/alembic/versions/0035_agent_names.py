"""Create stable unique agent display names."""

from alembic import op
from swarmdeck.db import ddl

revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE agent_names (
    id uuid PRIMARY KEY,
    name text NOT NULL UNIQUE,
    task_id uuid NOT NULL UNIQUE REFERENCES tasks(id),
    run_id uuid REFERENCES agent_runs(run_id),
    role text NOT NULL,
    assigned_at timestamptz NOT NULL DEFAULT now(),
    revision bigint NOT NULL DEFAULT 1,
    previous_names jsonb NOT NULL DEFAULT '[]'::jsonb,
    CONSTRAINT ck_agent_names_name CHECK (length(name) BETWEEN 1 AND 80),
    CONSTRAINT ck_agent_names_revision CHECK (revision >= 1),
    CONSTRAINT ck_agent_names_previous_names CHECK (jsonb_typeof(previous_names) = 'array')
)""")
    op.execute("CREATE INDEX ix_agent_names_assigned_at ON agent_names (assigned_at, id)")
    ddl.monotonic(op, "agent_names", "revision")
    ddl.grant_runtime(op, "agent_names", "SELECT", "INSERT", "UPDATE")


def downgrade() -> None:
    op.execute("DROP TABLE agent_names")
