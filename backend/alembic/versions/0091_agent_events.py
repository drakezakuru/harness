"""0091_agent_events: персистентные шаги агента (step/tool/output/error/status).

Revision: 0091
Revises: 0090

Откат: выключить запись флагом SWARMDECK_AGENT_EVENTS=0; таблицу оставить.
"""
from alembic import op

revision = "0091"
down_revision = "0090"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE TABLE agent_events ("
        "id uuid PRIMARY KEY, project_id uuid, session_id uuid, task_id uuid NOT NULL, run_id uuid, "
        "seq bigint NOT NULL, kind text NOT NULL CHECK (kind IN ('step','tool','output','status','error')), "
        "tool text, file text, summary text NOT NULL DEFAULT '', payload jsonb NOT NULL DEFAULT '{}'::jsonb, "
        "created_at timestamptz NOT NULL DEFAULT clock_timestamp(), "
        "CONSTRAINT uq_agent_events_task_seq UNIQUE (task_id, seq))"
    )
    op.execute("CREATE INDEX ix_agent_events_project_created ON agent_events (project_id, created_at)")
    op.execute("CREATE INDEX ix_agent_events_session ON agent_events (session_id, created_at)")
    op.execute("GRANT SELECT, INSERT ON agent_events TO swarmdeck_runtime")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS agent_events")
